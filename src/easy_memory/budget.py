"""
事务内预占、未知计费和持久化的供应商熔断账本。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import sqlite3
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta

from .config import Config
from .database import transaction
from .models import Usage
from .schema import schema_version
from .util import as_datetime, iso_time

METRICS = ("calls", "input_tokens", "output_tokens", "micro_cny")
AGGREGATE = """
SELECT count(*) AS calls,
 coalesce(sum(CASE WHEN state='settled' THEN used_in ELSE reserved_in END),0) AS input_tokens,
 coalesce(sum(CASE WHEN state='settled' THEN used_out ELSE reserved_out END),0) AS output_tokens,
 coalesce(sum(CASE WHEN state='settled' THEN used_micro ELSE reserved_micro END),0) AS micro_cny,
 coalesce(sum(state='unknown'),0) AS unknown_calls,
 coalesce(sum(state='reserved'),0) AS reserved_calls,
 coalesce(sum(CASE WHEN state<>'settled' THEN reserved_in ELSE 0 END),0) AS reserved_input_tokens,
 coalesce(sum(CASE WHEN state<>'settled' THEN reserved_out ELSE 0 END),0) AS reserved_output_tokens,
 coalesce(sum(CASE WHEN state<>'settled' THEN reserved_micro ELSE 0 END),0) AS reserved_micro_cny,
 coalesce(sum(state='settled'),0) AS settled_calls,
 coalesce(sum(CASE WHEN state='settled' THEN used_in ELSE 0 END),0) AS settled_input_tokens,
 coalesce(sum(CASE WHEN state='settled' THEN used_out ELSE 0 END),0) AS settled_output_tokens,
 coalesce(sum(CASE WHEN state='settled' THEN used_micro ELSE 0 END),0) AS settled_micro_cny,
 coalesce(sum(CASE WHEN state='settled' AND (used_in>reserved_in OR used_out>reserved_out
                                           OR used_micro>reserved_micro) THEN 1 ELSE 0 END),0) AS overrun_calls
FROM usage_ledger WHERE started_at>=? AND started_at<?
"""


def recover_interrupted_calls(con, now: int) -> None:
    """
    在命令写锁内一并恢复两个阶段的预占；未知计费继续占用额度并参与熔断。

    @param con 未开启事务的记忆库写连接。
    @param now 发现中断的 UTC 毫秒。
    @return 无。
    @throws sqlite3.Error 账本或任务状态无法恢复。
    """
    with transaction(con):
        con.execute("""
            UPDATE usage_ledger SET state='unknown',ended_at=max(started_at,?),error_code='E_PROVIDER_INTERRUPTED'
            WHERE state='reserved'
            """, (now,))
        con.execute("UPDATE distill_jobs SET state='queued' WHERE state='running'")


@dataclass(frozen=True, slots=True)
class ModelRoute:

    """
    一次阶段选路的目标、有效熔断状态和可持久化的首选原截止时间。

    @param model 本次实际目标；空字符串可表示 Qoder 默认模型。
    @param circuit 实际目标的熔断详情，不作为公开响应直接输出。
    @param primary_cutoff 仅当因已有首选熔断直切备选时有值。
    @return 不可变的选路结果。
    """

    model: str
    circuit: dict
    primary_cutoff: int | None = None


class BudgetManager:

    """
    共享日月额度，按实际模型判定熔断和防重放；调用方负责写事务及命令锁。

    @param con 独立记忆库连接。
    @param config 已验证的预算与阶段模型设置。
    @return 不自动读写数据库的账本管理器。
    """

    def __init__(self, con, config: Config):
        """
        绑定预算、时区和账本连接，不触发写入。

        @param con 独立记忆库连接。
        @param config 已验证的设置。
        @return 无。
        """
        self.con = con
        self.config = config
        self.settings = config.budget
        self.tz = config.tz
        self.provider = config.distill["provider"]
        self.models = config.models
        self.cooldown_ms = self.settings["cooldown_seconds"] * 1000
        self.cost_limits_enabled = bool(self.settings["daily_cost_micro_cny"] or self.settings["monthly_cost_micro_cny"])
        self.cost_priced = bool(self.settings["input_micro_cny_per_million_tokens"] and
                                self.settings["output_micro_cny_per_million_tokens"])

    def _cost(self, input_units: int, output_units: int) -> int:
        """
        以整数微元计量，并向上取整避免预占不足。

        @param input_units 输入 token 数。
        @param output_units 输出 token 数。
        @return 微元，价格缺失时报告层标注金额无法确认。
        """
        weighted = (input_units * self.settings["input_micro_cny_per_million_tokens"]
                    + output_units * self.settings["output_micro_cny_per_million_tokens"])
        return (weighted + 999_999) // 1_000_000

    def _bounds(self, now: int, *, month: bool) -> tuple[int, int]:
        """
        计算所选时区日或月的 UTC 左闭右开区间，兼容夏令时。

        @param now 本次操作的 UTC 毫秒。
        @param month 是否使用自然月。
        @return 周期的两个 UTC 毫秒边界。
        """
        day = as_datetime(now, self.tz).date()
        if month:
            start = day.replace(day=1)
            end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        else:
            start, end = day, day + timedelta(days=1)
        return tuple(int(datetime(d.year, d.month, d.day, tzinfo=self.tz).timestamp() * 1000) for d in (start, end))

    def _period(self, now: int, *, month: bool) -> dict:
        """
        聚合同一自然周期实际量及仍锁定的预占。

        @param now 当前 UTC 毫秒。
        @param month 是否为月统计。
        @return 使用量和剩余额度。
        """
        prefix = "monthly_" if month else "daily_"
        used = dict(self.con.execute(AGGREGATE, self._bounds(now, month=month)).fetchone())
        limits = {key: self.settings[prefix + ("cost_micro_cny" if key == "micro_cny" else key)] for key in METRICS}
        used["remaining"] = {k: (max(0, n - used[k]) if n else None) for k, n in limits.items()}
        return used

    def _circuit(self, now: int, model: str) -> dict:
        """
        跨阶段统计同一供应商和模型在最近重置之后的连续故障。

        @param now 当前 UTC 毫秒。
        @param model 实际目标模型。
        @return 熔断标记、连续故障数及 UTC 毫秒截止时间。
        @throws sqlite3.Error 无法读取账本。
        """
        from .diagnostics import circuit_reset_at

        threshold = self.settings["failure_threshold"]
        rows = self.con.execute("""
            SELECT started_at,ended_at,error_code FROM usage_ledger WHERE provider=? AND model=?
            ORDER BY id DESC LIMIT ?
            """, (self.provider, model, threshold)).fetchall() if self.provider != "rule_only" else ()
        reset_at = circuit_reset_at(self.config, self.provider, model) if rows else None
        consecutive = 0
        for row in rows:
            if not (row["error_code"] or "").startswith("E_PROVIDER_"):
                break
            if reset_at is not None and (row["ended_at"] or row["started_at"]) <= reset_at:
                break
            consecutive += 1
        cutoff = None
        if consecutive >= threshold:
            latest = rows[0]
            ended = latest["ended_at"] if latest["ended_at"] is not None else latest["started_at"]
            cutoff = ended + self.cooldown_ms
        return {"open": cutoff is not None and now < cutoff, "failures": consecutive, "cutoff_ms": cutoff}

    def _public_circuit(self, circuit: dict) -> dict:
        """
        转换内部熔断时间，不改变公开响应的固定键。

        @param circuit 含整数截止时间的内部熔断详情。
        @return 熔断标记、连续故障数和 ISO 8601 恢复时间。
        """
        return {"open": circuit["open"], "failures": circuit["failures"],
                "until": iso_time(circuit["cutoff_ms"], self.tz)}

    def circuit_state(self, now: int, *, model: str) -> dict:
        """
        查询实际目标模型的公开熔断状态，不探测或写入供应商。

        @param now 当前 UTC 毫秒。
        @param model 实际目标模型。
        @return 熔断标记、故障数和 ISO 8601 恢复时间。
        @throws sqlite3.Error 无法读取账本。
        """
        return self._public_circuit(self._circuit(now, model))

    def model_fallbacks(self) -> list[dict]:
        """
        仅返回与当前阶段槽位匹配的记录；旧库不查新表，也不执行迁移。

        @return 当前有效的阶段记录，包含尚未复探的过期记录。
        @throws sqlite3.Error 无法读取数据库状态。
        """
        if not any(slots["fallback"] for slots in self.models.values()) or schema_version(self.con) < 3:
            return []
        return [dict(row) for row in self.con.execute("SELECT * FROM model_fallbacks ORDER BY stage DESC")
                if row["provider"] == self.provider
                and row["primary_model"] == self.models[row["stage"]]["primary"]
                and row["fallback_model"] and row["fallback_model"] == self.models[row["stage"]]["fallback"]]

    def select_model(self, stage: str, now: int, *, fallbacks: list[dict] | None = None) -> ModelRoute:
        """
        为实时执行与只读预演选同一路线；活跃冷却期间不会提前探测首选。

        @param stage 蒸馏或整理阶段。
        @param now 选路时的 UTC 毫秒。
        @param fallbacks 同快照已读取的有效降级记录，缺省时现查。
        @return 实际目标及其熔断；不预占也不保存新状态。
        @throws sqlite3.Error 无法读取账本或降级记录。
        """
        slots = self.models[stage]
        primary, fallback = slots["primary"], slots["fallback"]
        if fallback:
            fallbacks = self.model_fallbacks() if fallbacks is None else fallbacks
            if any(row["stage"] == stage and now < row["retry_after"] for row in fallbacks):
                return ModelRoute(fallback, self._circuit(now, fallback))
        circuit = self._circuit(now, primary)
        if circuit["open"] and fallback:
            alternative = self._circuit(now, fallback)
            if not alternative["open"]:
                return ModelRoute(fallback, alternative, circuit["cutoff_ms"])
        return ModelRoute(primary, circuit)

    def effective_circuit(self, now: int, *, fallbacks: list[dict] | None = None) -> dict:
        """
        只报告实际阻断至少一个阶段的熔断；均可用时保留蒸馏目标的状态口径。

        @param now 当前 UTC 毫秒。
        @param fallbacks 同快照读取的有效阶段记录，缺省时现查。
        @return 与单模型相同结构的公开熔断摘要。
        @throws sqlite3.Error 无法读取账本或降级记录。
        """
        fallbacks = self.model_fallbacks() if fallbacks is None else fallbacks
        circuit = self.select_model("distill", now, fallbacks=fallbacks).circuit
        if not circuit["open"]:
            compact = self.select_model("compact", now, fallbacks=fallbacks).circuit
            if compact["open"]:
                circuit = compact
        return self._public_circuit(circuit)

    def prune_fallbacks(self) -> None:
        """
        在持锁的短写事务内删除已失配的阶段记录，不影响历史账本。

        @return 无。
        @throws sqlite3.Error 无法更新阶段状态。
        """
        self.con.executemany("""
            DELETE FROM model_fallbacks WHERE stage=?
              AND (provider<>? OR primary_model<>? OR fallback_model<>? OR fallback_model='')
            """, ((stage, self.provider, slots["primary"], slots["fallback"]) for stage, slots in self.models.items()))

    def record_fallback(self, stage: str, error: str, failed_at: int, *, retry_after: int | None = None) -> None:
        """
        在预占或首选结算的事务里保存阶段冷却；使用已有熔断截止时不顺延。

        @param stage 蒸馏或整理阶段。
        @param error 实际供应商故障码或 circuit_open。
        @param failed_at 首选请求结算或触发熔断的 UTC 毫秒。
        @param retry_after 已有熔断的截止时间，缺省为本次故障后一个冷却周期。
        @return 无。
        @throws sqlite3.Error 无法保存阶段状态。
        """
        slots = self.models[stage]
        self.con.execute("""
            INSERT INTO model_fallbacks(stage,provider,primary_model,fallback_model,error_code,failed_at,retry_after)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(stage) DO UPDATE SET provider=excluded.provider,
              primary_model=excluded.primary_model,fallback_model=excluded.fallback_model,error_code=excluded.error_code,
              failed_at=excluded.failed_at,retry_after=excluded.retry_after
            """, (stage, self.provider, slots["primary"], slots["fallback"], error, failed_at,
                  failed_at + self.cooldown_ms if retry_after is None else retry_after))

    def settle_for_fallback(self, stage: str, ledger_id: int, ended_at: int, usage: Usage | None, error: str) -> None:
        """
        切换前原子结算首选并开始冷却；阶段状态保存失败时仍尽量保全实际账本。

        @param stage 发生首选故障的阶段。
        @param ledger_id 首选的预占行，不是蒸馏任务 ID。
        @param ended_at 首选结束的 UTC 毫秒。
        @param usage 可核实的用量；为空时保留全额预占。
        @param error 本次首选实际发生的供应商故障码。
        @return 无；成功提交后才允许尝试备选。
        @throws sqlite3.Error 结算或阶段状态事务失败。
        """
        try:
            with transaction(self.con):
                self.settle_entry(ledger_id, ended_at, usage, error)
                self.record_fallback(stage, error, ended_at)
        except sqlite3.Error:
            with suppress(sqlite3.Error), transaction(self.con):
                self.settle_entry(ledger_id, ended_at, usage, error)
            raise

    def record_preempted(self, stage: str, route: ModelRoute) -> None:
        """
        预先熔断直切备选时，沿用首选原故障时点及截止时间。

        @param stage 本次预占所属阶段。
        @param route 已成功为实际目标预占的选路结果。
        @return 无，非直切路线不写入状态。
        @throws sqlite3.Error 无法保存阶段状态。
        """
        if route.primary_cutoff is not None:
            self.record_fallback(stage, "circuit_open", route.primary_cutoff - self.cooldown_ms,
                                 retry_after=route.primary_cutoff)

    def clear_fallback(self, stage: str) -> None:
        """
        在首选结果成功提交的同一事务内结束阶段降级。

        @param stage 本次首选成功的阶段。
        @return 无。
        @throws sqlite3.Error 无法更新阶段状态。
        """
        self.con.execute("DELETE FROM model_fallbacks WHERE stage=?", (stage,))

    def _expected(self, input_units: int, output_units: int) -> dict[str, int]:
        """
        得到一笔完整请求的预占量，费用按单笔向上取整。

        @param input_units 完整输入预占量。
        @param output_units 最大输出预占量。
        @return 调用、输入、输出和金额四项预占量。
        """
        return dict(zip(METRICS, (1, input_units, output_units, self._cost(input_units, output_units))))

    def _limit_reason(self, expected: dict[str, int], circuit: dict, periods) -> str | None:
        """
        用相同顺序判定真实单笔预占与预演累计预占的限制。

        @param expected 拟占用的四项额度。
        @param circuit 当前供应商的熔断状态。
        @param periods 按日、月顺序读取的已用量与剩余额度。
        @return 降级原因，None 代表额度允许。
        """
        if self.cost_limits_enabled and not self.cost_priced:
            return "E_BUDGET_PRICE_MISSING"
        if circuit["open"]:
            return "circuit_open"
        for period in periods:
            if any(left is not None and expected[k] > left for k, left in period["remaining"].items()):
                return "budget_exhausted"
        return None

    def eligibility(self, now: int, input_units: int, output_units: int, *, model: str) -> str | None:
        """
        依据实际模型熔断和全局账期判定能否预占，不豁免其他模型的未知用量。

        @param now 当前 UTC 毫秒。
        @param input_units 完整输入预占量。
        @param output_units 最大输出预占量。
        @param model 实际目标模型。
        @return 降级原因，None 代表额度允许。
        @throws sqlite3.Error 无法读取账本。
        """
        periods = (self._period(now, month=month) for month in (False, True))
        return self._limit_reason(self._expected(input_units, output_units), self._circuit(now, model), periods)

    def preview_reservation(self, snapshot: dict, planned: dict[str, int], input_units: int, output_units: int) -> str | None:
        """
        对同一账本快照试占本批额度；只在可预占时累加内存计数。

        @param snapshot 预演开始时的实际日月余额与熔断状态，保持不变。
        @param planned 本批已估算的各项预占量，仅本次预演使用。
        @param input_units 当前任务的完整输入预占量。
        @param output_units 当前任务的最大输出预占量。
        @return 降级原因，None 代表已计入预演。
        """
        expected = {k: amount + planned.get(k, 0) for k, amount in self._expected(input_units, output_units).items()}
        reason = self._limit_reason(expected, snapshot["circuit"], (snapshot["day"], snapshot["month"]))
        if reason is None:
            planned.update(expected)
        return reason

    def replay_blocker(self, job_id: int, *, model: str) -> str | None:
        """
        预占跨模型互斥；未知用量只阻断同目标，原任务同目标也不能重放已结算请求。

        @param job_id 本次准备发出的任务。
        @param model 实际目标模型。
        @return 同任务或重叠证据的阻断原因，无冲突时为 None。
        @throws sqlite3.Error 无法读取账本。
        """
        if self.con.execute("""
            SELECT 1 FROM usage_ledger WHERE job_id=? AND (state='reserved' OR (provider=? AND model=?)) LIMIT 1
            """, (job_id, self.provider, model)).fetchone():
            return "interrupted_request"
        if self.con.execute("""
            SELECT 1 FROM job_events proposed JOIN job_events covered ON covered.event_id=proposed.event_id
              JOIN usage_ledger u ON u.job_id=covered.job_id
            WHERE proposed.job_id=? AND (u.state='reserved' OR (u.state='unknown' AND u.provider=? AND u.model=?)) LIMIT 1
            """, (job_id, self.provider, model)).fetchone():
            return "evidence_already_reserved"
        return None

    def reserve(self, job_id: int, now: int, input_units: int, output_units: int,
                *, model: str) -> tuple[int | None, str | None]:
        """
        在同一短写事务内检查实际目标的重放和额度，再写入预占行。

        @param job_id 已领取、即将调用的任务。
        @param now 预占的 UTC 毫秒。
        @param input_units 完整脱敏请求的预算量。
        @param output_units 最大输出预算量。
        @param model 实际目标模型。
        @return 账本主键与降级原因，仅成功预占时有主键。
        @throws sqlite3.Error 无法读取或写入账本。
        """
        reason = self.replay_blocker(job_id, model=model) or self.eligibility(now, input_units, output_units, model=model)
        if reason:
            return None, reason
        entry = self.con.execute("""
            INSERT INTO usage_ledger(job_id,provider,model,started_at,state,reserved_in,reserved_out,reserved_micro)
            VALUES(?,?,?,?,'reserved',?,?,?)
            """, (job_id, self.provider, model, now, input_units, output_units, self._cost(input_units, output_units))).lastrowid
        return entry, None

    def compact_replay_blocker(self, project_id: int, compact_key: str, *, model: str) -> str | None:
        """
        同一整理输入有进行中预占时一律拒绝，未知用量只阻断同目标。

        @param project_id 整理作用域内部 ID。
        @param compact_key 实际可发送输入的稳定指纹。
        @param model 实际目标模型。
        @return 未确认调用的原因，无冲突时为 None。
        @throws sqlite3.Error 无法读取账本。
        """
        row = self.con.execute("""
            SELECT 1 FROM usage_ledger WHERE compact_project_id=? AND compact_key=?
              AND (state='reserved' OR (state='unknown' AND provider=? AND model=?)) LIMIT 1
            """, (project_id, compact_key, self.provider, model)).fetchone()
        return "interrupted_request" if row else None

    def compact_blocker(self, project_id: int, compact_key: str, now: int, *, model: str, force: bool) -> str | None:
        """
        只读检查整理重放及同输入的连续候选失败；强刷只豁免候选冷却。

        @param project_id 整理作用域内部 ID。
        @param compact_key 实际可发送输入的稳定指纹。
        @param now 当前 UTC 毫秒。
        @param model 实际目标模型；候选冷却不区分模型。
        @param force 当前作用域是否显式强刷。
        @return 阻断原因，无冲突时为 None。
        @throws sqlite3.Error 无法读取账本。
        """
        reason = self.compact_replay_blocker(project_id, compact_key, model=model)
        if reason or force:
            return reason

        rows = self.con.execute("""
            SELECT compact_key,ended_at,error_code FROM usage_ledger
            WHERE compact_project_id=? AND ended_at IS NOT NULL ORDER BY id DESC LIMIT 2
            """, (project_id,)).fetchall()
        if len(rows) != 2:
            return None
        latest, previous = rows
        if (abs(latest["ended_at"] - previous["ended_at"]) < self.cooldown_ms
                and now < latest["ended_at"] + self.cooldown_ms
                and all(row["compact_key"] == compact_key
                        and (row["error_code"] or "").partition(":")[0] == "E_CANDIDATE_INVALID" for row in rows)):
            return "candidate_cooldown"
        return None

    def reserve_compact(self, project_id: int, compact_key: str, now: int, input_units: int,
                        output_units: int, *, model: str, force: bool = False) -> tuple[int | None, str | None]:
        """
        在同一事务检查整理重放、候选冷却和共用额度，只为合格的实际目标写账本。

        @param project_id 整理作用域内部 ID。
        @param compact_key 本轮稳定输入指纹。
        @param now UTC 预占时间。
        @param input_units 完整请求的输入预占量。
        @param output_units 最大输出预占量。
        @param model 实际目标模型。
        @param force 当前作用域是否显式强刷。
        @return 账本主键与降级原因，仅成功预占时有主键。
        @throws sqlite3.Error 无法读取或写入账本。
        """
        reason = (self.compact_blocker(project_id, compact_key, now, model=model, force=force)
                  or self.eligibility(now, input_units, output_units, model=model))
        if reason:
            return None, reason
        entry = self.con.execute("""
            INSERT INTO usage_ledger(compact_project_id,compact_key,provider,model,started_at,state,
                                     reserved_in,reserved_out,reserved_micro)
            VALUES(?,?,?,?,?,'reserved',?,?,?)
            """, (project_id, compact_key, self.provider, model, now, input_units, output_units,
                  self._cost(input_units, output_units))).lastrowid
        return entry, None

    def settle_entry(self, ledger_id: int, now: int, usage: Usage | None, error: str | None = None) -> None:
        """
        按预占行主键结算真实用量；缺少可信用量时保留完整预占，不重复结算。

        @param ledger_id 调用预占行主键。
        @param now 调用确认结束的 UTC 毫秒。
        @param usage 可核实的实际输入和输出量。
        @param error 稳定失败码或 None。
        @return 无。
        @throws sqlite3.Error 无法结算账本。
        """
        if usage is None:
            self.con.execute("""
                UPDATE usage_ledger SET state='unknown',ended_at=max(started_at,?),error_code=?
                WHERE id=? AND state='reserved'
                """, (now, error, ledger_id))
            return
        i, o = usage.input_tokens, usage.output_tokens
        self.con.execute("""
            UPDATE usage_ledger SET state='settled',ended_at=max(started_at,?),used_in=?,used_out=?,used_micro=?,error_code=?
            WHERE id=? AND state='reserved'
            """, (now, i, o, self._cost(i, o), error, ledger_id))

    def summarize(self, now: int, *, stage: str = "distill") -> dict:
        """
        返回全局日月余额和该阶段实际路线的熔断，不预占或探测供应商。

        @param now 状态查询的 UTC 毫秒。
        @param stage 显示熔断的阶段，默认蒸馏。
        @return 带价格口径的账本摘要。
        @throws sqlite3.Error 无法读取账本或阶段状态。
        """
        return {"day": self._period(now, month=False), "month": self._period(now, month=True),
                "circuit": self._public_circuit(self.select_model(stage, now).circuit),
                "cost_limits_enabled": self.cost_limits_enabled, "cost_priced": self.cost_priced}
