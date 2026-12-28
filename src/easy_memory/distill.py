"""
固定任务证据复核、外发预算预占、蒸馏降级与事实提交。

@since 2026-12-28
@author Easy Coding With Qoder
"""

from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from .budget import BudgetManager
from .config import Config, project_ignored
from .database import transaction
from .distillers import make_distiller
from .distillers.base import ProviderError
from .distillers.rule_only import RuleOnlyDistiller
from .errors import EmemError
from .facts import insert_candidates
from .models import ProjectRef, Usage
from .preprocess import build_packet, classify_sensitivity
from .scan import prepare_snapshot
from .sources import SOURCES
from .util import clip_bytes, now_ms
from .validation import validate_candidates

JOBS = """
SELECT j.*,s.thread_id,s.digest AS session_digest,s.state AS session_state,
       p.id AS pid,p.source,p.external_id,p.project_key,p.name,p.root,p.enabled
FROM distill_jobs j JOIN sessions s ON s.id=j.session_id JOIN projects p ON p.id=s.project_id
WHERE j.state='queued'
ORDER BY coalesce((SELECT max(e.occurred_at) FROM job_events x JOIN source_events e ON e.id=x.event_id
                   WHERE x.job_id=j.id),s.last_activity) DESC,j.id DESC LIMIT ?
"""


def recover_interrupted_jobs(con, budget: BudgetManager, now: int) -> None:
    """
    将上次进程遗留的领取状态恢复；已预占的任务禁止重复外发。

    @param con 当前写事务。
    @param budget 已绑定账本。
    @param now 本次恢复的 UTC 毫秒。
    @return 无。
    """
    for (job,) in con.execute("SELECT id FROM distill_jobs WHERE state='running'").fetchall():
        budget.mark_unknown(job, now, "E_PROVIDER_INTERRUPTED")
    con.execute("UPDATE distill_jobs SET state='queued' WHERE state='running'")


def _evidence(con, job):
    """
    按固定序号读取当前可用证据；有任一引用过期时整项任务失效。

    @param con 当前数据库连接。
    @param job 含任务和项目标识的行。
    @return 固定顺序证据或空元组。
    """
    rows = con.execute("""
        SELECT x.seq,e.*, EXISTS(SELECT 1 FROM tombstones t WHERE t.project_id=? AND t.target='event'
                        AND t.digest=e.event_key) AS forgotten
        FROM job_events x JOIN source_events e ON e.id=x.event_id WHERE x.job_id=? ORDER BY x.seq
        """, (job["pid"], job["id"])).fetchall()
    return rows if all(r["current"] and r["excerpt"] and not r["forgotten"] for r in rows) else ()


def _plan(con, config: Config, job, provider):
    """
    判断本地或外部路线并压缩外发证据，使完整请求符合输入预算。

    @param con 当前数据库连接。
    @param config 本次任务配置。
    @param job 任务、会话和项目的快照。
    @param provider 配置选择的蒸馏器，本阶段只计算请求大小。
    @return 本地证据、外发证据、输入额度及不能外发的理由。
    """
    rows = _evidence(con, job)
    sensitive = any(classify_sensitivity(r[0]) for r in con.execute(
        "SELECT excerpt FROM source_events WHERE session_id=? AND current=1", (job["session_id"],)))
    packet = build_packet(job["project_key"], rows, config.limits.max_candidates, sensitive=sensitive)
    if not packet.evidence:
        return packet, packet, 0, "evidence_changed"
    if provider.name == "rule_only":
        return packet, packet, 0, None
    if sensitive:
        return packet, packet, 0, "sensitive_evidence"
    allowed = config.distill["external_projects"]
    if job["project_key"] not in allowed and job["external_id"] not in allowed:
        return packet, packet, 0, "project_not_authorized"
    limits = config.limits
    size = provider.request_units(packet, limits)
    if size <= limits.max_input_tokens:
        return packet, packet, size, None
    direct = tuple(e for e in packet.evidence if e.role == "user")
    for cap in (512, 256, 128, 64, 32):
        outgoing = replace(packet, evidence=tuple(replace(e, text=clip_bytes(e.text, cap)) for e in direct))
        size = provider.request_units(outgoing, limits)
        if direct and size <= limits.max_input_tokens:
            return packet, outgoing, size, None
    return packet, packet, 0, "input_limit"


def _provider_config_reason(provider) -> str | None:
    """
    验证静态供应商资格，不发请求、不启动程序，也不保留凭证。

    @param provider 本次命令选择的蒸馏器。
    @return 端点、模型、环境变量或可执行文件的配置降级原因。
    """
    try:
        if provider.name == "qoder_cli":
            provider.executable()
        elif provider.name == "openai_compatible":
            provider.key(provider.endpoint())
    except ProviderError as exc:
        return exc.code
    return None


def claim_job(con, budget: BudgetManager, job_id: int, now: int, input_units: int, output_units: int,
              *, external: bool) -> str | None:
    """
    在一个短事务内领取任务并且在需要时预占额度。

    @param con 记忆库写连接，外部持有命令锁。
    @param budget 同一数据库连接的账本。
    @param job_id 待领取任务。
    @param now UTC 毫秒。
    @param input_units 完整调用输入预占量。
    @param output_units 最大输出预占量。
    @param external 是否计划调用外部蒸馏器。
    @return 降级原因或无，调用只能在预占提交后开始。
    """
    with transaction(con):
        con.execute("UPDATE distill_jobs SET state='running' WHERE id=? AND state='queued'", (job_id,))
        if external:
            reason = budget.reserve(job_id, now, input_units, output_units)
            if reason == "interrupted_request":
                budget.mark_unknown(job_id, now, "E_PROVIDER_INTERRUPTED")
            return reason
    return None


def commit_result(con, budget: BudgetManager, job, candidates, origin: str, now: int, reason: str | None,
                  *, request_ended_at: int | None, usage: Usage | None) -> int:
    """
    将账本、事实/证据/索引及任务结果提交为不可分割的一步。

    @param con 仍持单写者锁的记忆库连接。
    @param budget 任务预算账本。
    @param job 当前任务行。
    @param candidates 核心校验后的事实。
    @param origin 实际生成事实的供应商。
    @param now 完成 UTC 毫秒。
    @param reason 可选降级原因。
    @param request_ended_at 待结算调用的实际结束时间；未预占时为 None。
    @param usage 能确认的实际用量；不可确认时为 None。
    @return 新事实数。
    """
    with transaction(con):
        if request_ended_at is not None:
            budget.settle(job["id"], request_ended_at, usage, reason)
        count = insert_candidates(con, job["pid"], job["id"], candidates, origin, now)
        con.execute("UPDATE distill_jobs SET state=?,reason=?,finished_at=? WHERE id=?",
                    ("fallback" if reason else "done", reason, now, job["id"]))
        con.execute("""
            UPDATE sessions SET state='clean' WHERE id=? AND state='ready' AND NOT EXISTS(
              SELECT 1 FROM distill_jobs WHERE session_id=sessions.id AND state IN ('queued','running'))
            """, (job["session_id"],))
        return count


def project_eligible(config: Config, job) -> bool:
    """
    按当前设置校验已登记项目，预演也应排除禁止处理的项目。

    @param config 当前来源排除规则。
    @param job 已联接项目字段的任务。
    @return 项目当前是否允许处理。
    """
    return bool(job["enabled"] and not project_ignored(config.source["ignore_projects"], job["external_id"],
                                                       job["name"], job["root"]))


def execute_job(con, config: Config, job, adapter, provider, budget: BudgetManager, clock: Callable[[], int],
                stats: Counter, reasons: Counter) -> None:
    """
    复核当前来源、项目授权与版本，最多向一个外部供应商发送一次。

    @param con 记忆库写连接；不会跨 I/O 保持写事务。
    @param config 当前配置。
    @param job 待领取任务。
    @param adapter 来源的只读复核适配器。
    @param provider 配置的蒸馏器。
    @param budget 同库预算账本。
    @param clock 任务复核、预占和完成时分别取 UTC 毫秒。
    @param stats 完成、降级及调用计数。
    @param reasons 结构化原因计数。
    @return 无。
    @throws EmemError 活动来源无法安全重新验证，任务留待下一次。
    """
    enabled = project_eligible(config, job)
    project = ProjectRef(job["source"], job["external_id"], job["name"], Path(job["root"]) if job["root"] else None)
    snapshot = adapter.read_thread(project, job["thread_id"]) if enabled else None
    checked_at = clock()
    is_stable = (snapshot is not None and not snapshot.excluded and not snapshot.busy
                 and checked_at - snapshot.last_activity >= config.source["idle_seconds"] * 1000
                 and job["snapshot_hash"] == job["session_digest"] == prepare_snapshot(config, project, snapshot)[1])
    if not is_stable or not _evidence(con, job):
        reason = "snapshot_changed" if enabled else "project_excluded"
        with transaction(con):
            con.execute("UPDATE distill_jobs SET state='obsolete',reason=?,finished_at=? WHERE id=?",
                        (reason, checked_at, job["id"]))
            if enabled:
                con.execute("UPDATE sessions SET state='watch',stable=0 WHERE id=?", (job["session_id"],))
        stats["obsolete"] += 1
        reasons[reason] += 1
        return
    packet, outgoing, size, reason = _plan(con, config, job, provider)
    if provider.name != "rule_only" and not reason:
        reason = _provider_config_reason(provider)
    external = provider.name != "rule_only" and not reason
    started_at = clock()
    blocker = claim_job(con, budget, job["id"], started_at, size, config.limits.max_output_tokens, external=external)
    reason = reason or blocker
    request_ended_at = usage = None
    if external and not reason:
        try:
            result = provider.generate(outgoing, config.limits)
        except ProviderError as exc:
            stats["provider_calls"] += int(exc.sent)
            reason = exc.code
            usage = None if exc.sent else Usage(0, 0)
        else:
            stats["provider_calls"] += 1
            usage = result.usage
        request_ended_at = max(started_at, clock())
        if not reason:
            try:
                candidates = validate_candidates(result.payload, outgoing)
            except EmemError as exc:
                reason = exc.code
    origin = provider.name if request_ended_at is not None and not reason else "rule_only"
    if origin == "rule_only":
        response = RuleOnlyDistiller().generate(packet, config.limits)
        candidates = validate_candidates(response.payload, packet, external=False)
    finished = max(started_at if request_ended_at is None else request_ended_at, clock())
    stats["facts_created"] += commit_result(con, budget, job, candidates, origin, finished, reason,
                                            request_ended_at=request_ended_at, usage=usage)
    stats["fallback" if reason else "done"] += 1
    if reason:
        reasons[reason] += 1


def distill(con, config: Config, now: int, *, limit: int = 20, dry_run: bool = False, adapter=None,
            clock: Callable[[], int] = now_ms) -> dict:
    """
    逐项处理已稳定的任务；预演检查静态资格并在同一快照累计预算，不复核来源。

    @param con 未开启事务的命令读或写连接。
    @param config 已验证的设置。
    @param now 只读预演的 UTC 毫秒。
    @param limit 最大领取数。
    @param dry_run 是否只预演路线与预算，不写账本或调用供应商。
    @param adapter 用于隔离复核的来源边界，缺省使用配置来源。
    @param clock 实际执行阶段的 UTC 毫秒时钟。
    @return 选中、完成、降级、过期及供应商调用计数等。
    @throws EmemError 活动数据源暂不可用，details 给出已完成阶段。
    """
    budget = BudgetManager(con, config)
    provider = make_distiller(config)
    stats = Counter(dict.fromkeys(("selected", "done", "fallback", "obsolete", "facts_created", "provider_calls"), 0))
    reasons = Counter()
    if dry_run:
        # 普通读事务固定队列和账本；不用会获得写锁的 BEGIN IMMEDIATE。
        con.execute("BEGIN")
        try:
            jobs = con.execute(JOBS.replace("j.state='queued'", "j.state IN ('queued','running')"), (limit,)).fetchall()
            stats["selected"] = len(jobs)
            snapshot = budget.summarize(now)
            planned = {}
            static_reason = _provider_config_reason(provider)
            max_output = config.limits.max_output_tokens
            for job in jobs:
                if not project_eligible(config, job):
                    reasons["project_excluded"] += 1
                    continue
                _, _, size, reason = _plan(con, config, job, provider)
                if provider.name != "rule_only" and not reason:
                    reason = static_reason or budget.replay_blocker(job["id"]) or budget.preview_reservation(
                        snapshot, planned, size, max_output)
                if reason:
                    reasons[reason] += 1
            return {**stats, "reasons": dict(reasons), "dry_run": True,
                    "estimated_provider_calls": planned.get("calls", 0), "budget": snapshot}
        finally:
            con.rollback()
    with transaction(con):
        recover_interrupted_jobs(con, budget, clock())
    jobs = con.execute(JOBS, (limit,)).fetchall()
    stats["selected"] = len(jobs)
    adapter = adapter or SOURCES[config.source["adapter"]](config)
    try:
        for job in jobs:
            execute_job(con, config, job, adapter, provider, budget, clock, stats, reasons)
    except EmemError as exc:
        raise EmemError(exc.code, **exc.details, distill={**stats, "reasons": dict(reasons)}) from None
    return {**stats, "reasons": dict(reasons), "dry_run": False}
