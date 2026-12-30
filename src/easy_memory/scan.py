"""
增量游标、稳定观察、来源事件修订和幂等任务入队。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass

from .config import Config
from .database import bump_revision, invalidate_briefs, transaction
from .errors import EmemError
from .facts import register_project, revoke_evidence
from .models import ProjectRef, SessionSnapshot, SourceCursor, SourceMessage
from .preprocess import REDACTED, content_digest, sanitize_text
from .schema import migrate
from .sources import SOURCES
from .sources.base import SourceAdapter
from .util import digest

CONTRACT_VERSION = 1


@dataclass(frozen=True, slots=True)
class PreparedEvent:

    """
    读取后一次清洗的事件，只保留清洁文本、定位和摘要。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    key: str

    checksum: str

    excerpt: str | None

    meta: SourceMessage


def prepare_snapshot(config: Config, project: ProjectRef, snapshot: SessionSnapshot) -> tuple[list[PreparedEvent], str]:
    """
    从当前投影重算稳定摘要；扫描与外发前复核采用同一规则。

    @param config 当前生效的配置。
    @param project 已验证的来源范围。
    @param snapshot 来源白名单快照。
    @return 脱敏事件及包含阻塞状态的快照摘要。
    """
    events = []
    for message in snapshot.messages:
        clean = sanitize_text(message.text, home=config.home, project=project.root)
        if not clean.text and not clean.sensitive:
            continue
        key = digest([project.source, project.external_id, snapshot.thread_id, message.message_id])
        checksum = content_digest(message.role, clean.text, clean.sensitive)
        excerpt = clean.text or None
        if clean.sensitive and excerpt is not None and REDACTED not in excerpt:
            excerpt = excerpt + "\n" + REDACTED
        # 原始正文不随已清洗的事件进入后续治理。
        meta = SourceMessage(message.message_id, message.run_id, message.ordinal, message.provider,
                             message.role, message.occurred_at, message.source_updated, "")
        events.append(PreparedEvent(key, checksum, excerpt, meta))
    identity = digest([[(e.key, e.checksum) for e in events], snapshot.markers, snapshot.busy, snapshot.excluded])
    return events, identity


def upsert_event(con, project: int, session: int, event: PreparedEvent, now: int) -> str:
    """
    仅对可见语义变更建新版本，不能复活已经被遗忘的稳定事件。

    @param con 当前批次写事务。
    @param project 内部项目 ID。
    @param session 内部会话 ID。
    @param event 已脱敏的事件。
    @param now 本批 UTC 毫秒。
    @return 可用于报告的 new_events、updated_events 或空字符串。
    """
    if con.execute("SELECT 1 FROM tombstones WHERE project_id=? AND target='event' AND digest=?",
                   (project, event.key)).fetchone():
        return ""
    old = con.execute("SELECT * FROM source_events WHERE event_key=? ORDER BY revision DESC LIMIT 1",
                      (event.key,)).fetchone()
    if old and old["current"]:
        if old["content_hash"] == event.checksum:
            return ""
        revoke_evidence(con, old["id"], now)
    meta = event.meta
    con.execute("""
        INSERT INTO source_events(session_id,event_key,revision,run_id,ordinal,message_id,provider,role,
                                  occurred_at,source_updated,content_hash,excerpt,current)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1)
        """, (session, event.key, old["revision"] + 1 if old else 1, meta.run_id, meta.ordinal, meta.message_id,
              meta.provider, meta.role, meta.occurred_at, meta.source_updated, event.checksum, event.excerpt))
    return "updated_events" if old else "new_events"


def enqueue_jobs(con, config: Config, session: int, project_key: str, thread_id: str, snapshot_hash: str, now: int) -> int:
    """
    将曾有未确认调用的证据单独分组，再按 run 绑定固定编号；能否外发由实际目标的账本判定。

    @param con 与观察状态关联的批次事务。
    @param config 蒸馏证据数量设置。
    @param session 内部会话 ID。
    @param project_key 匿名项目 key。
    @param thread_id 稳定来源标识。
    @param snapshot_hash 当前可处理的快照摘要。
    @param now UTC 毫秒。
    @return 新入队或可安全再入队任务数量。
    """
    rows = con.execute("""
        SELECT e.*, EXISTS(SELECT 1 FROM job_events x JOIN distill_jobs j ON j.id=x.job_id
                           WHERE x.event_id=e.id AND j.state IN ('queued','running','done','fallback')) AS processed,
                    EXISTS(SELECT 1 FROM job_events x JOIN usage_ledger u ON u.job_id=x.job_id
                           WHERE x.event_id=e.id AND u.state IN ('reserved','unknown')) AS local_only
        FROM source_events e WHERE e.session_id=? AND e.current=1 AND e.excerpt IS NOT NULL
        ORDER BY e.ordinal,e.run_id,e.role='assistant',e.occurred_at,e.message_id
        """, (session,)).fetchall()
    by_run = defaultdict(list)
    for row in rows:
        by_run[row["local_only"], row["run_id"]].append(row)
    maximum = config.distill["max_evidence"]
    packs = []
    for (local_only, _), group in by_run.items():
        new = [r for r in group if not r["processed"]]
        users = [r for r in group if r["role"] == "user"]
        if not new or not users:
            continue
        direct = [r for r in new if r["role"] == "user"]
        reply = next((r for r in new if r["role"] == "assistant"), None)
        if not direct and (reply is None or maximum == 1):
            continue
        if not direct:
            direct = users[-1:]
        size = maximum - int(reply is not None and maximum > 1)
        for i in range(0, len(direct), size):
            chunk = direct[i:i + size]
            if reply is not None and maximum > 1:
                chunk = chunk + [reply]
            if packs and packs[-1][0] == local_only:
                previous = packs[-1][1]
                if len(previous) + len(chunk) <= maximum and not ({r["id"] for r in previous} & {r["id"] for r in chunk}):
                    previous.extend(chunk)
                    continue
            packs.append((local_only, chunk))
    count = 0
    for local_only, entries in packs:
        identity = [project_key, thread_id, [(r["event_key"], r["revision"], r["content_hash"]) for r in entries],
                    CONTRACT_VERSION]
        if local_only:
            identity.append("local_recovery")
        input_hash = digest(identity)
        job = con.execute("""
            INSERT INTO distill_jobs(session_id,input_hash,snapshot_hash,state,created_at) VALUES(?,?,?,'queued',?)
            ON CONFLICT(input_hash) DO UPDATE SET state='queued',snapshot_hash=excluded.snapshot_hash,finished_at=NULL,
                                                 reason=NULL
              WHERE distill_jobs.state='obsolete'
                AND NOT EXISTS(SELECT 1 FROM usage_ledger u WHERE u.job_id=distill_jobs.id)
            RETURNING id
            """, (session, input_hash, snapshot_hash, now)).fetchone()
        if not job:
            continue
        con.executemany("INSERT OR IGNORE INTO job_events(job_id,seq,event_id) VALUES(?,?,?)",
                        ((job[0], i, row["id"]) for i, row in enumerate(entries, 1)))
        count += 1
    return count


def observe_session(con, config: Config, project: ProjectRef, pid: int, project_key: str,
                    snapshot: SessionSnapshot, now: int, stats: Counter) -> None:
    """
    应用一条独立观察，只有同摘要、足够闲置且无阻塞才可入队。

    @param con 当前批次写事务。
    @param config 闲置、稳定次数和证据包设置。
    @param project 已验证的本机项目。
    @param pid 数据库项目 ID。
    @param project_key 匿名项目 key。
    @param snapshot 本次扫描得到的线程记录。
    @param now 本次扫描唯一 UTC 时间。
    @param stats 累加本批可核查计数。
    @return 无。
    @throws sqlite3.Error 无法写入会话、证据或关联账本。
    """
    previous = con.execute("SELECT * FROM sessions WHERE project_id=? AND thread_id=?",
                           (pid, snapshot.thread_id)).fetchone()
    if snapshot.excluded and previous is None:
        return
    events, summary = prepare_snapshot(config, project, snapshot)
    same = previous is not None and previous["digest"] == summary
    independent = previous is None or now > previous["observed_at"]
    stable = (previous["stable"] + int(independent)) if same else 1
    if snapshot.excluded:
        stable, state = 0, "excluded"
    elif snapshot.busy:
        stable, state = 0, "busy"
    elif stable < config.source["minimum_stable_observations"] or now - snapshot.last_activity < config.source["idle_seconds"] * 1000:
        state = "watch"
    else:
        state = "ready"
    session = con.execute("""
        INSERT INTO sessions(project_id,thread_id,source_updated,last_activity,observed_at,digest,stable,state)
        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(project_id,thread_id) DO UPDATE SET
          source_updated=excluded.source_updated,last_activity=excluded.last_activity,
          observed_at=max(sessions.observed_at,excluded.observed_at),digest=excluded.digest,
          stable=excluded.stable,state=excluded.state RETURNING id
        """, (pid, snapshot.thread_id, snapshot.source_updated, snapshot.last_activity, now, summary, stable, state)).fetchone()[0]
    if not same:
        con.execute("""
            UPDATE usage_ledger SET state='unknown',ended_at=max(started_at,?),error_code='E_PROVIDER_INTERRUPTED'
            WHERE state='reserved' AND job_id IN (SELECT id FROM distill_jobs WHERE session_id=? AND state='running')
            """, (now, session))
        con.execute("""
            UPDATE distill_jobs SET state='obsolete',reason='snapshot_changed',finished_at=?
            WHERE session_id=? AND state IN ('queued','running')
            """, (now, session))
    if previous and (not same or (previous["state"] in {"ready", "clean"}) != (state in {"ready", "clean"})):
        if con.execute("""
            SELECT 1 FROM source_events e JOIN fact_evidence fe ON fe.event_id=e.id
            JOIN facts f ON f.id=fe.fact_id WHERE e.session_id=? AND f.status='active' LIMIT 1
            """, (session,)).fetchone():
            invalidate_briefs(con, {pid})
            bump_revision(con)
    keys = {e.key for e in events}
    for row in con.execute("SELECT id,event_key FROM source_events WHERE session_id=? AND current=1", (session,)).fetchall():
        if row["event_key"] not in keys:
            revoke_evidence(con, row["id"], now)
    for event in events:
        stat = upsert_event(con, pid, session, event, now)
        if stat:
            stats[stat] += 1
    stats["eligible_runs"] += len({m.run_id for m in snapshot.messages})
    if state in {"watch", "busy"}:
        stats["watching"] += 1
    if state == "ready":
        stats["queued"] += enqueue_jobs(con, config, session, project_key, snapshot.thread_id, summary, now)
        if not con.execute("SELECT 1 FROM distill_jobs WHERE session_id=? AND state IN ('queued','running')", (session,)).fetchone():
            con.execute("UPDATE sessions SET state='clean' WHERE id=?", (session,))


def advance_cursor(con, project: ProjectRef, cursor: SourceCursor, policy: str, reconciled: int) -> None:
    """
    提交已完整处理的复合位置，与本批新增事件和任务同一事务。

    @param con 当前批次写事务。
    @param project 游标所属来源范围。
    @param cursor 已确认的复合水位。
    @param policy 已应用的过滤和预处理策略摘要。
    @param reconciled 最近一次完整对账 UTC 毫秒。
    @return 无。
    """
    con.execute("""
        INSERT INTO source_cursors VALUES(?,?,?,?,?,?) ON CONFLICT(source,external_id) DO UPDATE SET
          high_at=excluded.high_at,high_id=excluded.high_id,reconciled_at=excluded.reconciled_at,
          policy_hash=excluded.policy_hash
        """, (project.source, project.external_id, cursor.high_at, cursor.high_id, reconciled, policy))


def reconcile_source(con, adapter: SourceAdapter, projects: tuple[ProjectRef, ...]) -> dict[str, tuple[int, str]]:
    """
    对比项目清单，关闭缺失或禁止项目，但保留历史审计数据。

    @param con 本次目录同步的事务连接。
    @param adapter 当前静态注册的来源。
    @param projects 完整的项目发现结果，包含排除项。
    @return 正常项目从来源 ID 到内部 ID/key 的映射。
    """
    discovered = {p.external_id for p in projects}
    for row in con.execute("SELECT id,external_id FROM projects WHERE source=? AND enabled=1", (adapter.name,)).fetchall():
        if row["external_id"] not in discovered:
            con.execute("UPDATE projects SET enabled=0 WHERE id=?", (row["id"],))
            invalidate_briefs(con, {row["id"]})
            bump_revision(con)
    result = {}
    for ref in projects:
        if ref.excluded and not con.execute("SELECT 1 FROM projects WHERE source=? AND external_id=?",
                                            (ref.source, ref.external_id)).fetchone():
            continue
        pid = register_project(con, ref)
        if not ref.excluded:
            key = con.execute("SELECT project_key FROM projects WHERE id=?", (pid,)).fetchone()[0]
            result[ref.external_id] = (pid, key)
    return result


def scan(con, config: Config, now: int, *, dry_run: bool = False, adapter: SourceAdapter | None = None) -> dict:
    """
    发现项目并执行复合游标扫描；安全批次可独立提交，损坏批次保持原位置。

    @param con 读或写连接；预演只读取原数据库，其余调用须持命令写锁。
    @param config 当前配置。
    @param now 本轮唯一 UTC 时间。
    @param dry_run 在内存副本上预演，不持久化观察或队列。
    @param adapter 可注入的来源实现，默认已配置的 T3。
    @return 扫描计数及原因。
    @throws EmemError 来源失败，details 包含已完成批次和结构化计数。
    """
    adapter = adapter or SOURCES[config.source["adapter"]](config)
    if dry_run:
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as shadow:
            con.backup(shadow)
            shadow.row_factory = sqlite3.Row
            shadow.execute("PRAGMA trusted_schema=OFF")
            shadow.execute("PRAGMA temp_store=MEMORY")
            shadow.execute("PRAGMA foreign_keys=ON")
            migrate(shadow)
            return {**scan(shadow, config, now, adapter=adapter), "dry_run": True}
    stats = Counter(dict.fromkeys(("projects", "threads", "eligible_runs", "new_events", "updated_events", "watching", "queued", "deferred"), 0))
    reasons = Counter()
    policy = digest([CONTRACT_VERSION, config.source])
    try:
        projects = tuple(adapter.discover())
        with transaction(con):
            enabled = reconcile_source(con, adapter, projects)
        stats["projects"] = len(enabled)
        for project in projects:
            if project.excluded:
                reasons[project.excluded] += 1
                continue
            pid, key = enabled[project.external_id]
            stored = con.execute("SELECT * FROM source_cursors WHERE source=? AND external_id=?",
                                 (project.source, project.external_id)).fetchone()
            cursor = SourceCursor(stored["high_at"], stored["high_id"]) if stored else SourceCursor()
            last = stored["reconciled_at"] if stored else 0
            same_policy = stored is not None and stored["policy_hash"] == policy
            full = not same_policy or now - last >= config.source["reconcile_seconds"] * 1000
            sessions = con.execute("SELECT thread_id,source_updated,state FROM sessions WHERE project_id=?", (pid,)).fetchall()
            pending = {s["thread_id"] for s in sessions if s["state"] in {"busy", "watch", "ready"}}
            known = {s["thread_id"]: s["source_updated"] if same_policy else -1 for s in sessions}
            for batch in adapter.scan_incremental(project, cursor, now_ms=now, pending_threads=pending,
                                                  reconcile=full, known=known):
                reasons.update(batch.skipped)
                if not batch.complete:
                    raise EmemError("E_SOURCE_SCHEMA")
                with transaction(con):
                    for item in batch.threads:
                        stats["threads"] += 1
                        observe_session(con, config, project, pid, key, item, now, stats)
                    last = now if batch.reconciled else last
                    applied = policy if batch.reconciled or same_policy else (stored["policy_hash"] if stored else "")
                    advance_cursor(con, project, batch.cursor, applied, last)
    except EmemError as exc:
        stats["deferred"] += 1
        reasons.update(exc.details.get("skipped", {}))
        raise EmemError(exc.code, **{k: v for k, v in exc.details.items() if k != "skipped"},
                        scan={**stats, "skipped": dict(reasons)}) from None
    return {**stats, "skipped": dict(reasons), "dry_run": False}
