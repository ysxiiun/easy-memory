"""
固定任务证据复核、外发预算预占、蒸馏降级与事实提交。

@since 2026-12-28
@author Easy Coding With Qoder
"""

from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from .budget import BudgetManager, recover_interrupted_calls
from .config import Config, load_config, project_ignored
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


def _current_config(config: Config) -> Config | None:
    """
    重新读取用户授权，配置缺失或无效时不沿用旧设置。

    @param config 提供同一命令的受管 Home。
    @return 当前有效配置，不可用时为 None。
    """
    try:
        return load_config(config.home)
    except EmemError:
        return None


def _same_project(con, job) -> bool:
    """
    在授权生效处复核登记状态及身份，不依赖批次入口时的联表行。

    @param con 当前记忆库连接。
    @param job 批次选择时固定的项目字段。
    @return 项目登记与选择时一致。
    """
    row = con.execute("SELECT enabled,external_id,name,root FROM projects WHERE id=?", (job["pid"],)).fetchone()
    return row is not None and tuple(row) == tuple(job[key] for key in ("enabled", "external_id", "name", "root"))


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


def commit_result(con, job, candidates, origin: str, now: int, reason: str | None) -> int:
    """
    与授权复核和账本结算同事务写入事实、证据、索引及任务结果。

    @param con 当前写事务的记忆库连接。
    @param job 当前任务行。
    @param candidates 核心校验后的事实。
    @param origin 实际生成事实的供应商。
    @param now 完成 UTC 毫秒。
    @param reason 可选降级原因。
    @return 新事实数。
    """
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


def _stable_thread(config: Config, project: ProjectRef, job, adapter, clock: Callable[[], int]) -> tuple[bool, int]:
    """
    在业务事务外按当前来源设置复核项目授权和线程摘要。

    @param config 此次复核前重载的有效配置。
    @param project 任务登记的项目及其固定根。
    @param job 任务固定的线程与摘要。
    @param adapter 可注入的测试适配器；生产路径绑定当前配置。
    @param clock 来源返回后读取的 UTC 毫秒时钟。
    @return 线程是否仍合格且一致，以及本次检查时间。
    @throws EmemError 受保护的来源不可安全读取。
    """
    source = adapter if adapter is not None else SOURCES[config.source["adapter"]](config)
    snapshot = source.read_thread(project, job["thread_id"])
    checked_at = clock()
    stable = (snapshot is not None and not snapshot.excluded and not snapshot.busy
              and checked_at - snapshot.last_activity >= config.source["idle_seconds"] * 1000
              and job["snapshot_hash"] == job["session_digest"] == prepare_snapshot(config, project, snapshot)[1])
    return stable, checked_at


def _obsolete_job(con, job, now: int, reason: str, *, observe: bool) -> None:
    """
    放弃陈旧任务；尚需复核的线程退回观察，等待下次扫描对齐。

    @param con 当前记忆库写事务。
    @param job 持有任务与会话身份的行。
    @param now 本次确认过期的 UTC 毫秒。
    @param reason 过期的稳定原因。
    @param observe 是否重置会话观察状态。
    @return 无。
    """
    con.execute("UPDATE distill_jobs SET state='obsolete',reason=?,finished_at=? WHERE id=?", (reason, now, job["id"]))
    if observe:
        con.execute("UPDATE sessions SET state='watch',stable=0 WHERE id=?", (job["session_id"],))


def execute_job(con, config: Config, job, adapter, provider, budget: BudgetManager, clock: Callable[[], int],
                stats: Counter, reasons: Counter) -> bool:
    """
    复核当前来源、项目授权与版本，最多向一个外部供应商发送一次。

    @param con 记忆库写连接；不会跨来源或供应商 I/O 保持写事务。
    @param config 当前任务开始时的有效配置。
    @param job 待领取任务。
    @param adapter 可注入的只读测试适配器，缺省按实时配置绑定。
    @param provider 本任务可使用的蒸馏器。
    @param budget 同库预算账本，沿用实际预占的计费口径。
    @param clock 任务复核、预占和完成时分别取 UTC 毫秒。
    @param stats 完成、降级及调用计数。
    @param reasons 结构化原因计数。
    @return 本批授权是否仍可用于后续任务；一旦漂移，本批不可恢复外发。
    @throws EmemError 外发前的活动来源无法安全读取，任务留待下一次。
    """
    registered = _same_project(con, job)
    enabled = registered and project_eligible(config, job)
    project = ProjectRef(job["source"], job["external_id"], job["name"], Path(job["root"]) if job["root"] else None)
    stable, checked_at = _stable_thread(config, project, job, adapter, clock) if enabled else (False, clock())
    if not stable or not _evidence(con, job):
        reason = "snapshot_changed" if enabled else "project_excluded"
        with transaction(con):
            _obsolete_job(con, job, checked_at, reason, observe=enabled)
        stats["obsolete"] += 1
        reasons[reason] += 1
        return registered

    packet, outgoing, size, reason = _plan(con, config, job, provider)
    if provider.name != "rule_only" and not reason:
        reason = _provider_config_reason(provider)
    limits = config.limits
    started_at = clock()
    external = provider.name != "rule_only" and reason is None
    revoked = external and (not _same_project(con, job) or _current_config(config) != config)
    reason = "snapshot_changed" if revoked else reason
    blocker = claim_job(con, budget, job["id"], started_at, size, limits.max_output_tokens, external=external and not revoked)
    reason = reason or blocker

    request_ended_at = usage = None
    candidates = ()
    sent = False
    if external and not reason:
        # 预占提交后才可发送，并在真正进入适配器前复核可变授权。
        revoked = not _same_project(con, job) or _current_config(config) != config
        if revoked:
            usage = Usage(0, 0)
            reason = "snapshot_changed"
        else:
            try:
                result = provider.generate(outgoing, limits)
            except ProviderError as exc:
                sent = exc.sent
                reason = exc.code
                usage = exc.usage if sent else Usage(0, 0)
            else:
                sent = True
                usage = result.usage
                try:
                    candidates = validate_candidates(result.payload, outgoing)
                except EmemError as exc:
                    reason = exc.code
        request_ended_at = max(started_at, clock())
        stats["provider_calls"] += int(sent)

    live_config = _current_config(config) if sent else None
    verified_source = None
    if live_config is not None:
        try:
            stable, _ = _stable_thread(live_config, project, job, adapter, clock)
            if stable:
                verified_source = live_config.source
        except EmemError:
            # 来源读不到也不能使用旧证据降级；已发请求仍须结算。
            pass

    finished = max(started_at if request_ended_at is None else request_ended_at, clock())
    with transaction(con):
        current = _current_config(config)
        registered = _same_project(con, job)
        changed = revoked or current != config or not registered or (sent and live_config != config)
        stale_source = sent and (current is None or current.source != verified_source)
        if stale_source:
            reason = "snapshot_changed"
        if request_ended_at is not None:
            budget.settle(job["id"], request_ended_at, usage, reason or ("snapshot_changed" if changed else None))

        if stale_source:
            _obsolete_job(con, job, finished, reason, observe=registered)
        else:
            if changed:
                reason, candidates = "snapshot_changed", ()
            origin = provider.name if request_ended_at is not None and not reason else "rule_only"
            # 排除名单变化不改变已复核证据，但仍需按最新名单检查当前项目。
            if (origin == "rule_only" and registered and current is not None
                    and {**current.source, "ignore_projects": config.source["ignore_projects"]} == config.source
                    and (not changed or project_eligible(current, job))):
                response = RuleOnlyDistiller().generate(packet, current.limits)
                candidates = validate_candidates(response.payload, packet, external=False)
            stats["facts_created"] += commit_result(con, job, candidates, origin, finished, reason)

    stats["obsolete" if stale_source else "fallback" if reason else "done"] += 1
    if reason:
        reasons[reason] += 1
    return not changed


def distill(con, config: Config, now: int, *, limit: int = 20, dry_run: bool = False, adapter=None,
            clock: Callable[[], int] = now_ms, progress: Callable[[], None] | None = None) -> dict:
    """
    逐项处理已稳定的任务；预演检查静态资格并在同一快照累计预算，不复核来源。

    @param con 未开启事务的命令读或写连接。
    @param config 已验证的设置。
    @param now 只读预演的 UTC 毫秒。
    @param limit 最大领取数。
    @param dry_run 是否只预演路线与预算，不写账本或调用供应商。
    @param adapter 用于隔离复核的来源边界，缺省使用配置来源。
    @param clock 实际执行阶段的 UTC 毫秒时钟。
    @param progress 可选的同步进度回调，在每个任务完成后于事务外执行。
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
    recover_interrupted_calls(con, clock())
    jobs = con.execute(JOBS, (limit,)).fetchall()
    stats["selected"] = len(jobs)
    allow_external = provider.name != "rule_only"
    local = RuleOnlyDistiller()
    try:
        for job in jobs:
            current = _current_config(config)
            if current is None:
                reasons["snapshot_changed"] += 1
                break
            allow_external = allow_external and current == config
            selected = provider if allow_external else local
            unchanged = execute_job(con, current, job, adapter, selected, budget, clock, stats, reasons)
            allow_external = allow_external and unchanged
            if progress is not None:
                progress()
    except EmemError as exc:
        raise EmemError(exc.code, **exc.details, distill={**stats, "reasons": dict(reasons)}) from None
    return {**stats, "reasons": dict(reasons), "dry_run": False}
