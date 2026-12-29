"""
事务内预占、未知计费和持久化的供应商熔断账本。

@since 2026-12-28
@author Easy Coding With Qoder
"""

from datetime import datetime, timedelta

from .config import Config
from .database import transaction
from .models import Usage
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
    """
    with transaction(con):
        con.execute("""
            UPDATE usage_ledger SET state='unknown',ended_at=max(started_at,?),error_code='E_PROVIDER_INTERRUPTED'
            WHERE state='reserved'
            """, (now,))
        con.execute("UPDATE distill_jobs SET state='queued' WHERE state='running'")


class BudgetManager:

    """
    对给定 SQLite 连接读写预算；调用方负责事务与命令级写锁。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def __init__(self, con, config: Config):
        """
        绑定预算、时区和账本连接，不触发写入。

        @param con 独立记忆库连接。
        @param config 已验证的设置。
        @return 无。
        """
        self.con = con
        self.settings = config.budget
        self.tz = config.tz
        self.provider = config.distill["provider"]
        self.model = config.distill.get(self.provider, {}).get("model", "")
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

    def circuit_state(self, now: int) -> dict:
        """
        以最新连续供应商故障及结束时间判定熔断，候选校验失败中断连续计数。

        @param now 当前 UTC 毫秒。
        @return 熔断标记、近期供应商故障次数及恢复时间。
        """
        threshold = self.settings["failure_threshold"]
        rows = self.con.execute("""
            SELECT started_at,ended_at,error_code FROM usage_ledger WHERE provider=? AND model=?
            ORDER BY id DESC LIMIT ?
            """, (self.provider, self.model, threshold)).fetchall() if self.provider != "rule_only" else ()
        consecutive = 0
        for row in rows:
            if not (row["error_code"] or "").startswith("E_PROVIDER_"):
                break
            consecutive += 1
        cutoff = None
        if consecutive >= threshold:
            cutoff = (rows[0]["ended_at"] or rows[0]["started_at"]) + self.settings["cooldown_seconds"] * 1000
        return {"open": cutoff is not None and cutoff > now, "failures": consecutive,
                "until": iso_time(cutoff, self.tz)}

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

    def eligibility(self, now: int, input_units: int, output_units: int) -> str | None:
        """
        依据当前实际账期判定一笔调用能否获得预占。

        @param now 当前 UTC 毫秒。
        @param input_units 完整输入预占量。
        @param output_units 最大输出预占量。
        @return 降级原因，None 代表额度允许。
        """
        periods = (self._period(now, month=month) for month in (False, True))
        return self._limit_reason(self._expected(input_units, output_units), self.circuit_state(now), periods)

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

    def replay_blocker(self, job_id: int) -> str | None:
        """
        防止重试原任务或通过重新分包发送已经预占且未确认计费的事件版本。

        @param job_id 本次准备发出的任务。
        @return 重复请求的降级原因，或 None。
        """
        if self.con.execute("SELECT 1 FROM usage_ledger WHERE job_id=?", (job_id,)).fetchone():
            return "interrupted_request"
        if self.con.execute("""
            SELECT 1 FROM job_events proposed JOIN job_events covered ON covered.event_id=proposed.event_id
              JOIN usage_ledger u ON u.job_id=covered.job_id
            WHERE proposed.job_id=? AND u.state IN ('reserved','unknown') LIMIT 1
            """, (job_id,)).fetchone():
            return "evidence_already_reserved"
        return None

    def reserve(self, job_id: int, now: int, input_units: int, output_units: int) -> str | None:
        """
        在领取任务的短事务内逐个校验并写入唯一预占行。

        @param job_id 即将调用的任务。
        @param now 预占的 UTC 毫秒。
        @param input_units 完整脱敏请求的预算量。
        @param output_units 最大输出预算量。
        @return 降级原因或 None；只有 None 可执行外部调用。
        """
        reason = self.replay_blocker(job_id) or self.eligibility(now, input_units, output_units)
        if reason:
            return reason
        self.con.execute("""
            INSERT INTO usage_ledger(job_id,provider,model,started_at,state,reserved_in,reserved_out,reserved_micro)
            VALUES(?,?,?,?,'reserved',?,?,?)
            """, (job_id, self.provider, self.model, now, input_units, output_units, self._cost(input_units, output_units)))
        return None

    def mark_unknown(self, job_id: int, now: int, error: str | None) -> None:
        """
        记录计费不可确认的已预占调用，继续保留完整额度。

        @param job_id 已预占任务 ID。
        @param now 结束或发现中断的 UTC 毫秒。
        @param error 失败码；合法结果无用量时可为空。
        @return 无。
        """
        self.con.execute("""
            UPDATE usage_ledger SET state='unknown',ended_at=max(started_at,?),error_code=?
            WHERE job_id=? AND state='reserved'
            """, (now, error, job_id))

    def settle(self, job_id: int, now: int, usage: Usage | None, error: str | None = None) -> None:
        """
        如实结算可确认用量，不将超出预占视为失败；用量缺失则按未知保留占用。

        @param job_id 已预占任务 ID。
        @param now 结束的 UTC 毫秒。
        @param usage 适配器确认的实际用量。
        @param error 如实记录的本次降级错误码。
        @return 无。
        """
        self._settle("job_id", job_id, now, usage, error)

    def _settle(self, column: str, key: int, now: int, usage: Usage | None, error: str | None) -> None:
        """
        使用两阶段内部定义的账本键更新用量，不允许重复结算。

        @param column 固定内部列名，只能为 job_id 或 id。
        @param key 对应的账本定位值。
        @param now 计费确认或结束时间。
        @param usage 可确认用量，缺少时保留预占。
        @param error 稳定错误码或 None。
        @return 无。
        """
        if usage is None:
            self.con.execute(f"""
                UPDATE usage_ledger SET state='unknown',ended_at=max(started_at,?),error_code=?
                WHERE {column}=? AND state='reserved'
                """, (now, error, key))
            return
        i, o = usage.input_tokens, usage.output_tokens
        self.con.execute(f"""
            UPDATE usage_ledger SET state='settled',ended_at=max(started_at,?),used_in=?,used_out=?,used_micro=?,error_code=?
            WHERE {column}=? AND state='reserved'
            """, (now, i, o, self._cost(i, o), error, key))

    def compact_replay_blocker(self, project_id: int, compact_key: str) -> str | None:
        """
        检查同一作用域和同一外发输入是否仍有未确认调用。

        @param project_id 整理作用域内部 ID。
        @param compact_key 实际可发送输入的稳定指纹。
        @return 未确认调用的原因，没有冲突时为 None。
        """
        row = self.con.execute("""
            SELECT 1 FROM usage_ledger WHERE compact_project_id=? AND compact_key=?
            AND state IN ('reserved','unknown') LIMIT 1
            """, (project_id, compact_key)).fetchone()
        return "interrupted_request" if row else None

    def reserve_compact(self, project_id: int, compact_key: str, now: int, input_units: int,
                        output_units: int) -> tuple[int | None, str | None]:
        """
        在同一事务检查防重放和共用额度，只为合格请求写账本。

        @param project_id 整理作用域内部 ID。
        @param compact_key 本轮稳定输入指纹。
        @param now UTC 预占时间。
        @param input_units 完整请求的输入预占量。
        @param output_units 最大输出预占量。
        @return 账本主键与降级原因，仅成功预占时有主键。
        """
        reason = self.compact_replay_blocker(project_id, compact_key) or self.eligibility(now, input_units, output_units)
        if reason:
            return None, reason
        entry = self.con.execute("""
            INSERT INTO usage_ledger(compact_project_id,compact_key,provider,model,started_at,state,
                                     reserved_in,reserved_out,reserved_micro)
            VALUES(?,?,?,?,?,'reserved',?,?,?)
            """, (project_id, compact_key, self.provider, self.model, now, input_units, output_units,
                  self._cost(input_units, output_units))).lastrowid
        return entry, None

    def settle_entry(self, ledger_id: int, now: int, usage: Usage | None, error: str | None = None) -> None:
        """
        结算已预占的 Stage 2 调用；无法确认用量时保留预占与重放保护。

        @param ledger_id 调用预占行主键。
        @param now 调用确认结束的 UTC 毫秒。
        @param usage 可核实的实际输入和输出量。
        @param error 稳定失败码或 None。
        @return 无。
        """
        self._settle("id", ledger_id, now, usage, error)

    def summarize(self, now: int) -> dict:
        """
        返回日月余额与熔断，不占用预算或探测供应商。

        @param now 状态查询的 UTC 毫秒。
        @return 带价格口径的账本摘要。
        """
        return {"day": self._period(now, month=False), "month": self._period(now, month=True),
                "circuit": self.circuit_state(now), "cost_limits_enabled": self.cost_limits_enabled,
                "cost_priced": self.cost_priced}
