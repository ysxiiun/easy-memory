"""
事实与证据治理、双时间轴、检索索引和遗忘防回灌。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import hashlib
import re
import sqlite3
import uuid
from pathlib import Path

from .config import Config, normalize_project_name, project_ignored
from .database import bump_revision, invalidate_briefs
from .errors import EmemError
from .models import Kind, ProjectRef, Retirement
from .preprocess import cjk_bigrams, classify_sensitivity, content_digest, extract_entities, sanitize_text
from .util import canonical_json, conservative_units, digest, normalize_text
from .validation import MAX_FACT_BYTES, _evidence_clauses, preference_supported, statement_key

# SQL 片段只使用模块固定别名和参数，不拼接用户输入。
VALID = "f.status='active' AND f.valid_from<=:now AND (f.valid_to IS NULL OR f.valid_to>:now) AND (f.expires_at IS NULL OR f.expires_at>:now)"
NEGATION = re.compile(r"必须|不得|禁止|不要|\b(?:must|never|always)\b")


def enabled_projects(con, config: Config):
    """
    同时应用持久启用状态和当前黑名单，黑名单无需等待扫描生效。

    @param con 当前记忆库连接。
    @param config 当前有效配置。
    @return 可使用的项目行元组。
    """
    return tuple(p for p in con.execute("SELECT * FROM projects WHERE enabled=1 ORDER BY project_key")
                 if not project_ignored(config.source["ignore_projects"], p["external_id"], p["name"], p["root"]))


def invalidate_project_briefs(con, project, config: Config | None, *, restored: bool = False) -> None:
    """
    项目边界变化只清理受影响的正文；恢复可见时按恢复前的排除范围核实全局正文。

    @param con 已更新项目边界的写事务。
    @param project 被更新项目的内部 ID 与匿名键。
    @param config 当前可见性规则；缺省时无法证明全局已按该规则重建。
    @param restored 是否在原目录从禁用恢复可见。
    @return 无。
    """
    pid = project["id"]
    invalidate_briefs(con, {pid}, include_global=False)
    row = con.execute("""
        SELECT b.source_hash, EXISTS(SELECT 1 FROM facts WHERE project_id=?) AS had_facts,
               EXISTS(SELECT 1 FROM json_each(CASE WHEN json_valid(b.brief_json) THEN b.brief_json END,'$.workstreams') w
                      WHERE json_extract(CASE WHEN w.type='object' THEN w.value END,'$.project')=?) AS has_entry
        FROM briefs b WHERE b.project_id=1 AND b.brief_json IS NOT NULL
        """, (pid, project["project_key"])).fetchone()
    if row is None or not (row["had_facts"] or row["has_entry"]):
        return

    if config is not None and not row["has_entry"]:
        from .briefs import global_visibility_scope

        visible = {p["id"] for p in enabled_projects(con, config)}
        scope, hidden = global_visibility_scope(con, visible - {pid} if restored else visible)
        if pid in hidden and row["source_hash"].startswith(scope):
            if restored and len(hidden) > 1:
                # 仍有隐藏项目时保留其排除证明，不把旧正文标成已融合恢复后的材料。
                current_scope, _ = global_visibility_scope(con, visible)
                checksum = current_scope + row["source_hash"][len(scope):]
                con.execute("UPDATE briefs SET source_hash=? WHERE project_id=1", (checksum,))
            return

    invalidate_briefs(con, {1}, include_global=False)


def register_project(con, ref: ProjectRef, *, config: Config | None = None) -> int:
    """
    幂等登记已验证的作用域，目录名使用确定性的匿名 key。

    @param con 当前写事务连接。
    @param ref 已校验的来源项目。
    @param config 项目边界变化时核实全局正文的当前可见性规则。
    @return 数据库内部项目 ID。
    """
    previous = con.execute("SELECT * FROM projects WHERE source=? AND external_id=?",
                           (ref.source, ref.external_id)).fetchone()
    root = str(ref.root) if ref.root else None
    label = normalize_project_name(ref.name) or "项目"
    if previous:
        enabled = int(ref.excluded is None)
        if (label, root, enabled) != (previous["name"], previous["root"], previous["enabled"]):
            con.execute("UPDATE projects SET name=?,root=?,enabled=? WHERE id=?", (label, root, enabled, previous["id"]))
            if (root, enabled) != (previous["root"], previous["enabled"]):
                restored = root == previous["root"] and previous["enabled"] == 0 and enabled == 1
                invalidate_project_briefs(con, previous, config, restored=restored)
            bump_revision(con)
        return previous["id"]
    key_hash = hashlib.sha256((ref.source + "\0" + ref.external_id).encode()).hexdigest()
    for size in range(20, 65, 4):
        project_key = "p_" + key_hash[:size]
        if con.execute("SELECT 1 FROM projects WHERE project_key=?", (project_key,)).fetchone() is None:
            break
    return con.execute("INSERT INTO projects(project_key,source,external_id,name,root,enabled) VALUES(?,?,?,?,?,?)",
                       (project_key, ref.source, ref.external_id, label, root, ref.excluded is None)).lastrowid


def index_fact(con, fact_id: int, body: str) -> None:
    """
    同事务写入两个 FTS 索引与规范化实体。

    @param con 当前事实写事务。
    @param fact_id 内部事实 ID，同时为 FTS rowid。
    @param body 可检索的完整清洁正文。
    @return 无。
    """
    entities = extract_entities(body)
    text = normalize_text(body)
    con.execute("INSERT INTO facts_fts(rowid,text) VALUES(?,?)", (fact_id, text + " " + " ".join(entities)))
    con.execute("INSERT INTO facts_cjk_fts(rowid,grams) VALUES(?,?)", (fact_id, " ".join(cjk_bigrams(text))))
    con.executemany("INSERT INTO fact_entities(fact_id,entity) VALUES(?,?)", ((fact_id, e) for e in entities))


def unindex_fact(con, fact_id: int) -> None:
    """
    清除失效版本的两个全文索引及精确实体。

    @param con 当前事实写事务。
    @param fact_id 应退出召回的内部事实 ID。
    @return 无。
    """
    con.execute("DELETE FROM facts_fts WHERE rowid=?", (fact_id,))
    con.execute("DELETE FROM facts_cjk_fts WHERE rowid=?", (fact_id,))
    con.execute("DELETE FROM fact_entities WHERE fact_id=?", (fact_id,))


def apply_retirements(con, project: int, retirements: tuple[Retirement, ...], now: int) -> None:
    """
    在正式整理事务内关闭旧事实和查询索引，保留证据及人工链；自动替代不强制清空旧简报。

    @param con 当前 Stage 2 短事务。
    @param project 本次被整理的内部项目 ID。
    @param retirements 通过完整批次校验的自动替代关系。
    @param now 统一的提交 UTC 毫秒。
    @return 无。
    @throws sqlite3.IntegrityError 当前事实不再符合原子淘汰条件。
    """
    for entry in retirements:
        target = con.execute(f"SELECT valid_from,kind FROM facts f WHERE id=:id AND project_id=:project AND ({VALID})",
                             {"id": entry.replaced_by, "project": project, "now": now}).fetchone()
        if target is None:
            raise sqlite3.IntegrityError("replacement unavailable")
        changed = con.execute(f"""
            UPDATE facts AS f SET status='superseded',valid_to=max(valid_from,:replacement_start),retired_at=:now
            WHERE id=:old AND project_id=:project AND kind=:kind AND origin<>'manual' AND recorded_at<=:now AND ({VALID})
            """, {"old": entry.old_id, "project": project, "kind": target["kind"],
                  "replacement_start": target["valid_from"], "now": now}).rowcount
        if changed != 1:
            raise sqlite3.IntegrityError("retirement changed")
        con.execute("INSERT INTO fact_retirements(old_id,replaced_by) VALUES(?,?)", (entry.old_id, entry.replaced_by))
        unindex_fact(con, entry.old_id)


def expire_facts(con, now: int) -> int:
    """
    实体化自然到期并退出召回；简报是否归零按当前可见窗口统一判断。

    @param con 当前写事务连接。
    @param now UTC 毫秒。
    @return 刚失效的活动事实数。
    """
    ids = [row[0] for row in con.execute("""
        UPDATE facts SET status='expired',retired_at=max(recorded_at,?)
        WHERE status='active' AND expires_at<=? RETURNING id
        """, (now, now))]
    if not ids:
        return 0
    for fact_id in ids:
        unindex_fact(con, fact_id)

    bump_revision(con)
    return len(ids)


def _consumed_user_keys(con, project: int, checksum: str, kind: Kind, text: str, events, *,
                        external_preference: bool = False) -> tuple[set[str], bool]:
    """
    保留同摘要和历史复合事实的独立确认；外部偏好另识别人工纠偏形成的旧证据键。

    @param con 当前写事务。
    @param project 事实原作用域。
    @param checksum 同类同正文的规范摘要。
    @param kind 已验证的事实种类。
    @param text 当前事实正文。
    @param events 本轮有效证据行。
    @param external_preference 是否在写入外部偏好，撤证重评不使用新增限制。
    @return 已消费的稳定消息键，以及本轮是否要求独立确认。
    """
    rows = con.execute("""
        SELECT DISTINCT e.event_key FROM facts f LEFT JOIN fact_evidence x ON x.fact_id=f.id
        LEFT JOIN source_events e ON e.id=x.event_id AND e.role='user'
        WHERE f.project_id=? AND f.digest=? AND (f.status='expired' OR (f.kind='preference' AND
          (f.status='review' OR (f.status='revoked' AND (f.supersedes_id IS NOT NULL
            OR EXISTS(SELECT 1 FROM facts next WHERE next.supersedes_id=f.id))))))
        """, (project, checksum)).fetchall()
    consumed = {row[0] for row in rows if row[0] is not None}
    keys = {e["event_key"] for e in events if e["role"] == "user"} - consumed
    if keys and (clauses := tuple(map(statement_key, _evidence_clauses(text)))):
        compounds = con.execute("""
            SELECT DISTINCT e.event_key,f.body FROM source_events e
            JOIN fact_evidence x ON x.event_id=e.id JOIN facts f ON f.id=x.fact_id
            WHERE e.role='user' AND e.event_key IN (SELECT value FROM json_each(?))
              AND f.project_id=? AND f.kind=? AND f.digest!=?
              AND f.status IN ('active','expired','superseded')
            """, (canonical_json(sorted(keys)), project, kind, checksum))
        width = len(clauses)
        for key, body in compounds:
            previous = tuple(map(statement_key, _evidence_clauses(body)))
            if len(previous) > 1 and (
                any(previous[i:i + width] == clauses for i in range(len(previous) - width + 1))
                or (kind == Kind.PREFERENCE and preference_supported(text, body))
            ):
                consumed.add(key)

    keys -= consumed
    if external_preference and keys:
        consumed.update(row[0] for row in con.execute("""
            SELECT DISTINCT e.event_key FROM source_events e
            JOIN fact_evidence x ON x.event_id=e.id JOIN facts old ON old.id=x.fact_id
            JOIN facts replacement ON replacement.supersedes_id=old.id
            WHERE e.role='user' AND e.event_key IN (SELECT value FROM json_each(?)) AND old.project_id=?
              AND old.kind='preference' AND old.status='superseded'
              AND replacement.project_id=old.project_id AND replacement.origin='manual'
            """, (canonical_json(sorted(keys)), project)))
    return consumed, bool(rows or consumed)


def _preference_evidence(events, consumed: set[str], *, clean_only: bool):
    """
    从已引用或已绑定的有效证据中选取真人关联，不重新逐字审稿。

    @param events 未撤销也未遗忘的证据行。
    @param consumed 不可再次用作独立确认的稳定消息键。
    @param clean_only 是否要求整条消息无敏感内容。
    @return 符合绑定或撤证重评条件的证据行迭代器。
    """
    return (event for event in events if event["role"] == "user" and event["event_key"] not in consumed
            and (not clean_only or not classify_sensitivity(event["excerpt"])))


def _reassess(con, event_id: int, now: int, *, forgotten: bool = False) -> None:
    """
    撤证后重评活跃自动事实，同时使可能引用已自然老化事实的历史正文失效。

    @param con 当前写事务。
    @param event_id 失效或清空的证据 ID。
    @param now UTC 毫秒。
    @param forgotten 是否由遗忘操作引起，须同时移除证据关联。
    @return 无。
    """
    affected = con.execute("""
        SELECT f.id,f.project_id,f.kind,f.origin,f.status,f.digest,f.body
        FROM facts f JOIN fact_evidence x ON x.fact_id=f.id
        WHERE x.event_id=? AND f.status IN ('active','review','expired','superseded')
        """, (event_id,)).fetchall()
    for fact in affected:
        if fact["status"] not in {"active", "review"} or fact["origin"] == "manual":
            continue
        preference = fact["kind"] == Kind.PREFERENCE
        if preference and fact["status"] == "review":
            continue

        remaining = con.execute("""
            SELECT e.event_key,e.role,e.excerpt FROM fact_evidence x JOIN source_events e ON e.id=x.event_id
            WHERE x.fact_id=? AND e.role='user' AND e.current=1 AND e.excerpt IS NOT NULL
              AND NOT EXISTS(SELECT 1 FROM tombstones t WHERE t.project_id=? AND t.target='event' AND t.digest=e.event_key)
            """, (fact["id"], fact["project_id"]))
        if preference:
            proofs = remaining.fetchall()
            consumed, history = _consumed_user_keys(con, fact["project_id"], fact["digest"],
                                                    Kind.PREFERENCE, fact["body"], proofs)
            supported = next(_preference_evidence(proofs, consumed, clean_only=history), None)
        else:
            supported = remaining.fetchone()
        if supported is not None:
            continue

        con.execute("""
            UPDATE facts SET status=?,valid_to=CASE WHEN ? THEN valid_to ELSE max(valid_from,?) END,
            retired_at=CASE WHEN ? THEN retired_at ELSE max(recorded_at,?) END WHERE id=?
            """, ("review" if forgotten else "revoked", forgotten, now, forgotten, now, fact["id"]))
        unindex_fact(con, fact["id"])

    if forgotten:
        con.execute("DELETE FROM fact_evidence WHERE event_id=?", (event_id,))
    if affected:
        invalidate_briefs(con, {fact["project_id"] for fact in affected})
        bump_revision(con)


def revoke_evidence(con, event_id: int, now: int) -> None:
    """
    关闭当前证据版本、废弃旧队列，独立证据仍存在时保留事实。

    @param con 当前写事务。
    @param event_id 被替代或撤回的事件。
    @param now UTC 毫秒。
    @return 无。
    """
    con.execute("UPDATE source_events SET current=0 WHERE id=?", (event_id,))
    con.execute("""
        UPDATE distill_jobs SET state='obsolete',finished_at=?,reason='evidence_changed' WHERE state='queued'
        AND id IN (SELECT job_id FROM job_events WHERE event_id=?)
        """, (now, event_id))
    _reassess(con, event_id, now)


def _fact_digest(kind: Kind, body: str) -> str:
    """
    将事实种类和规范正文绑定到稳定摘要。

    @param kind 事实类型。
    @param body 已验证清洁正文。
    @return 事实摘要。
    """
    return digest([kind, normalize_text(body)])


def _insert(con, project: int, kind: Kind, body: str, checksum: str, evidence, now: int, *,
            occurred: int, status: str, origin: str, expiry: int | None, job=None, supersedes=None) -> str:
    """
    在共享写事务创建事实及其证据、全文和实体关联。

    @param con 当前写事务。
    @param project 内部项目 ID。
    @param kind 原子事实类型。
    @param body 原子正文。
    @param checksum 已计算的事实摘要。
    @param evidence 证据内部 ID 迭代器。
    @param now 系统记录时间。
    @param occurred 事实的发生和业务开始时间。
    @param status 目标状态。
    @param origin 可信来源名称。
    @param expiry 可选的到期时间。
    @param job 可选的自动任务 ID。
    @param supersedes 可选前一版本的 ID。
    @return 新的完整 public ID。
    """
    public_id = "f_" + uuid.uuid4().hex
    retired = now if status == "expired" else None
    fact_id = con.execute("""
        INSERT INTO facts(public_id,project_id,job_id,kind,status,origin,body,digest,occurred_at,valid_from,
                          expires_at,recorded_at,retired_at,supersedes_id)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (public_id, project, job, kind, status, origin, body, checksum, occurred, occurred,
              expiry, now, retired, supersedes)).lastrowid
    con.executemany("INSERT INTO fact_evidence(fact_id,event_id) VALUES(?,?)", ((fact_id, e) for e in evidence))
    if status == "active":
        index_fact(con, fact_id, body)
    bump_revision(con)
    return public_id


def _manual_evidence(con, text: str, now: int) -> int:
    """
    为人工治理建立独立直接证据，不依赖会话。

    @param con 当前写事务。
    @param text 已验证清洁正文。
    @param now UTC 毫秒。
    @return 新建人工证据的内部 ID。
    """
    event_id = uuid.uuid4().hex
    return con.execute("""
        INSERT INTO source_events(event_key,revision,message_id,role,occurred_at,source_updated,content_hash,excerpt,current)
        VALUES(?,1,?,'manual',?,?,?,?,1)
        """, (digest(["manual", event_id]), event_id, now, now, content_digest("manual", text), text)).lastrowid


def _manual_body(body: str, config: Config, project, now: int, expiry: int | None, kind: Kind):
    """
    在人工写入入口规范化正文、校验显式时效并计算摘要。

    @param body 用户明确授权保存的文本。
    @param config 当前配置。
    @param project 当前项目的数据库行。
    @param now UTC 毫秒。
    @param expiry 显式到期时间。
    @param kind 写入类型。
    @return 完整清洁正文、到期时间与摘要。
    @throws EmemError 正文不安全、时效不合法或命中 tombstone。
    """
    cleaned = sanitize_text(body, home=config.home, project=Path(project["root"]) if project["root"] else None)
    if cleaned.sensitive or not cleaned.text or conservative_units(cleaned.text) > MAX_FACT_BYTES:
        raise EmemError("E_USAGE")
    if expiry is not None and expiry <= now:
        raise EmemError("E_CONFLICT")
    return cleaned.text, expiry, _fact_digest(kind, cleaned.text)


def _tombstoned(con, project: int, target: str, checksum: str) -> bool:
    """
    查询项目局部的持久遗忘摘要。

    @param con 当前数据库连接。
    @param project 内部项目 ID。
    @param target 事实或来源事件。
    @param checksum 规范化摘要或事件 key。
    @return 是否已被遗忘。
    """
    return con.execute("SELECT 1 FROM tombstones WHERE project_id=? AND target=? AND digest=?",
                       (project, target, checksum)).fetchone() is not None


def _clear_briefs_before_add(con, config: Config, project: int, now: int) -> None:
    """
    在新输入写入前清除已归零的项目或全局旧正文，避免新事实让旧正文重新可读。

    @param con 本次写入所在的事务。
    @param config 提交时的作用域可见性。
    @param project 本次写入的内部项目 ID。
    @param now 用于简报有效性和滚动窗口的提交时刻。
    @return 无。
    """
    scopes = {pid for (pid,) in con.execute("""
        SELECT project_id FROM briefs WHERE project_id IN (1,?) AND (brief_json IS NOT NULL OR pending_global=1)
        """, (project,))}
    if scopes:
        from .briefs import clear_empty_briefs, collect_inputs

        inputs = collect_inputs(con, config, now)
        clear_empty_briefs(con, (inputs[pid] for pid in scopes & inputs.keys()))


def add_fact(con, config: Config, project, kind: Kind, body: str, now: int, expiry: int | None = None) -> dict:
    """
    在同一项目内幂等人工补录；事实及其直接证据一起提交。

    @param con 当前写事务。
    @param config 当前设置。
    @param project 已解析的项目行。
    @param kind 事实类型。
    @param body 完整人工正文。
    @param now UTC 毫秒。
    @param expiry 可选显式过期时间。
    @return public_id 和是否真正新增。
    @throws EmemError 正文、有效期或遗忘冲突。
    """
    text, expiry, checksum = _manual_body(body, config, project, now, expiry, kind)
    expire_facts(con, now)
    pid = project["id"]
    if _tombstoned(con, pid, "fact", checksum):
        raise EmemError("E_CONFLICT")
    existing = con.execute("SELECT public_id FROM facts WHERE project_id=? AND digest=? AND status='active'",
                           (pid, checksum)).fetchone()
    if existing:
        return {"public_id": existing[0], "created": False}

    if pid != 1 or kind in {Kind.PREFERENCE, Kind.RULE}:
        _clear_briefs_before_add(con, config, pid, now)
    event = _manual_evidence(con, text, now)
    public_id = _insert(con, pid, kind, text, checksum, (event,), now, occurred=now,
                        status="active", origin="manual", expiry=expiry)
    return {"public_id": public_id, "created": True}


def correct_fact(con, config: Config, public_id: str, body: str, now: int, *,
                 kind: Kind | None = None, expiry: int | None = None) -> dict:
    """
    关闭目标版本的双时间轴并创建独立人工后继，不自动改写其他事实。

    @param con 当前持锁的写事务。
    @param config 当前配置。
    @param public_id 被纠正的完整 ID。
    @param body 人工确认的替代正文。
    @param now UTC 毫秒。
    @param kind 可选替换类型，默认继承原类型。
    @param expiry 可选显式到期时间。
    @return 旧 ID、新 ID 与新状态。
    @throws EmemError 不存在、已失效或与另一活动版本冲突。
    """
    expire_facts(con, now)
    old = con.execute("SELECT * FROM facts WHERE public_id=?", (public_id,)).fetchone()
    if not old:
        raise EmemError("E_NOT_FOUND")
    project = next((p for p in enabled_projects(con, config) if p["id"] == old["project_id"]), None)
    if project is None:
        raise EmemError("E_NOT_FOUND")
    if (old["status"] not in {"active", "review"} or old["retired_at"] is not None
            or now < max(old["valid_from"], old["recorded_at"])
            or con.execute("SELECT 1 FROM facts WHERE supersedes_id=?", (old["id"],)).fetchone()):
        raise EmemError("E_CONFLICT")

    kind = kind or Kind(old["kind"])
    text, expiry, checksum = _manual_body(body, config, project, now, expiry, kind)
    pid = old["project_id"]
    if _tombstoned(con, pid, "fact", checksum) or con.execute("""
        SELECT 1 FROM facts WHERE project_id=? AND digest=? AND status='active' AND id<>?
        """, (pid, checksum, old["id"])).fetchone():
        raise EmemError("E_CONFLICT")
    con.execute("UPDATE facts SET status='superseded',valid_to=?,retired_at=? WHERE id=?", (now, now, old["id"]))
    unindex_fact(con, old["id"])
    event = _manual_evidence(con, text, now)
    new_id = _insert(con, pid, kind, text, checksum, (event,), now, occurred=now, status="active",
                     origin="manual", expiry=expiry, supersedes=old["id"])
    invalidate_briefs(con, {pid})
    return {"old_id": public_id, "new_id": new_id, "status": "active"}


def forget_fact(con, public_id: str, now: int) -> dict:
    """
    清空完整版本链和原证据摘录，保留防回灌所需的不可逆摘要。

    @param con 当前持锁的写事务。
    @param public_id 要遗忘的任一版本 ID。
    @param now UTC 毫秒。
    @return 被清理的版本与新增 tombstone 数。
    @throws EmemError 完整事实 ID 不存在或已被遗忘。
    """
    anchor = con.execute("SELECT id,project_id FROM facts WHERE public_id=? AND status<>'deleted'", (public_id,)).fetchone()
    if not anchor:
        raise EmemError("E_NOT_FOUND")
    chain = con.execute("""
        WITH RECURSIVE chain(id) AS (
          SELECT ? UNION SELECT f.supersedes_id FROM facts f JOIN chain c ON f.id=c.id WHERE f.supersedes_id IS NOT NULL
          UNION SELECT f.id FROM facts f JOIN chain c ON f.supersedes_id=c.id
        ) SELECT f.id,f.digest FROM chain c JOIN facts f ON f.id=c.id
        """, (anchor["id"],)).fetchall()
    ids = [f["id"] for f in chain]
    entries = set()
    for fact in chain:
        entries.add(("fact", fact["digest"]))
        entries.update(("event", row[0]) for row in con.execute("""
            SELECT e.event_key FROM source_events e JOIN fact_evidence x ON x.event_id=e.id WHERE x.fact_id=?
            """, (fact["id"],)))
        con.execute("""
            UPDATE facts SET status='deleted',body='',valid_to=coalesce(valid_to,max(valid_from,?)),
              retired_at=coalesce(retired_at,max(recorded_at,?)) WHERE id=?
            """, (now, now, fact["id"]))
        unindex_fact(con, fact["id"])
    count = 0
    for target, checksum in sorted(entries):
        count += con.execute("INSERT OR IGNORE INTO tombstones VALUES(?,?,?,?)",
                             (anchor["project_id"], target, checksum, now)).rowcount
        if target == "event":
            for (event,) in con.execute("SELECT id FROM source_events WHERE event_key=?", (checksum,)).fetchall():
                con.execute("UPDATE source_events SET excerpt=NULL,current=0 WHERE id=?", (event,))
                revoke_evidence(con, event, now)
                _reassess(con, event, now, forgotten=True)
    con.executemany("DELETE FROM fact_evidence WHERE fact_id=?", ((i,) for i in ids))
    con.executemany("DELETE FROM fact_retirements WHERE old_id=? OR replaced_by=?", ((i, i) for i in ids))
    con.executemany("DELETE FROM brief_baseline WHERE fact_id=?", ((i,) for i in ids))
    invalidate_briefs(con, {anchor["project_id"]})
    bump_revision(con)
    return {"forgotten_versions": len(chain), "tombstones": count}


def insert_candidates(con, config: Config, project: int, job: int, candidates, origin: str, now: int) -> int:
    """
    提交校验后的自动事实，在新增有效输入前清理已归零的简报。

    @param con 当前写事务。
    @param config 本次提交使用的可见性规则。
    @param project 任务已确认的内部项目 ID。
    @param job 当前任务 ID。
    @param candidates 核心校验通过的事实候选。
    @param origin 实际采用的蒸馏器。
    @param now UTC 毫秒。
    @return 新产生的活动事实和仅供复核的事实数。
    """
    expire_facts(con, now)
    created = 0
    checked_briefs = False
    for fact in candidates:
        checksum = _fact_digest(fact.kind, fact.text)
        if _tombstoned(con, project, "fact", checksum):
            continue
        prior = con.execute("""
            SELECT id,status FROM facts WHERE project_id=? AND digest=? AND status IN ('active','review','superseded')
            ORDER BY CASE status WHEN 'superseded' THEN 0 WHEN 'active' THEN 1 ELSE 2 END,id DESC LIMIT 1
            """, (project, checksum)).fetchone()
        if prior and prior["status"] == "superseded":
            continue

        evidence = []
        for item in fact.evidence:
            row = con.execute("SELECT * FROM source_events WHERE id=? AND current=1 AND excerpt IS NOT NULL",
                              (item.event_id,)).fetchone()
            if row is not None and not _tombstoned(con, project, "event", row["event_key"]):
                evidence.append(row)
        if len(evidence) != len(fact.evidence):
            continue

        external_preference = fact.kind == Kind.PREFERENCE and origin != "rule_only"
        consumed, history = _consumed_user_keys(con, project, checksum, fact.kind, fact.text, evidence,
                                                external_preference=external_preference)
        if fact.kind == Kind.PREFERENCE:
            evidence = list(_preference_evidence(evidence, consumed, clean_only=history or external_preference))
        elif history:
            evidence = [e for e in evidence if e["event_key"] not in consumed]
        user_times = [e["occurred_at"] for e in evidence if e["role"] == "user"]
        if not evidence or history and not user_times:
            continue

        if prior and prior["status"] == "active":
            added = con.executemany("INSERT OR IGNORE INTO fact_evidence VALUES(?,?)",
                                    ((prior["id"], e["id"]) for e in evidence)).rowcount
            if added:
                bump_revision(con)
            continue

        predecessor = None
        if prior:
            if fact.kind != Kind.PREFERENCE:
                continue
            # 同一版本链保证从待审或新版本发起遗忘都能清理确认后的事实。
            predecessor = con.execute("""
                SELECT f.id FROM facts f WHERE f.project_id=? AND f.digest=? AND f.status IN ('review','revoked')
                AND NOT EXISTS(SELECT 1 FROM facts next WHERE next.supersedes_id=f.id) ORDER BY f.id DESC LIMIT 1
                """, (project, checksum)).fetchone()

        occurred = max(user_times) if user_times else max(e["occurred_at"] for e in evidence)
        status = "active" if user_times else "review"
        if status == "active" and fact.kind == Kind.RULE:
            body = statement_key(fact.text)
            paired = NEGATION.search(body)
            if paired:
                for (previous,) in con.execute("SELECT body FROM facts WHERE project_id=? AND kind='rule' AND status='active'", (project,)):
                    old_body = statement_key(previous)
                    old_marker = NEGATION.search(old_body)
                    positive = {"必须", "must", "always"}
                    if (old_marker and (paired[0] in positive) != (old_marker[0] in positive)
                            and NEGATION.sub("", body, count=1).strip() == NEGATION.sub("", old_body, count=1).strip()):
                        status = "review"
                        break

        if status == "active" and not checked_briefs and (project != 1 or fact.kind in {Kind.PREFERENCE, Kind.RULE}):
            _clear_briefs_before_add(con, config, project, now)
            checked_briefs = True
        _insert(con, project, fact.kind, fact.text, checksum, (e["id"] for e in evidence), now,
                occurred=occurred, status=status, origin=origin, expiry=None, job=job,
                supersedes=predecessor[0] if predecessor is not None else None)
        created += 1
    return created
