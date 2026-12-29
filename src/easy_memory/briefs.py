"""
简报当前输入、确定性正文、失效判断及有界只读输出。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass

from .config import Config
from .facts import VALID, enabled_projects
from .models import CompactResult
from .preprocess import REDACTED, classify_sensitivity
from .schema import schema_version
from .util import DAY_MS, canonical_json, clip_bytes, conservative_units, digest, iso_time
from .validation import EMPTY_SECTION, PROJECT_SECTIONS

MIN_NEW_FACTS = 5
PROJECT_BRIEF_BYTES = 3072
GLOBAL_BRIEF_BYTES = 2304
BRIEF_RESPONSE_BYTES = 12000

# 包含本地项目名的全局正文保留 1500B 给 12000B 外层响应的元数据、入口与换行。
GLOBAL_DISPLAY_BYTES = 10500
PROJECT_ENTRIES = 10
PROJECT_KINDS = ({"note"}, {"decision", "rule", "preference"}, {"decision", "note", "incident"}, {"task"})
SECTION_BREAK = re.compile(r"[。！？\n；： \t]")
SECTION_TOKEN = re.compile(r"[A-Za-z0-9._:/-]")


@dataclass(slots=True)
class BriefInput:

    """
    同一 SQLite 快照内的事实、证据状态及已存简报。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    project: sqlite3.Row

    facts: tuple[sqlite3.Row, ...]

    evidence: dict[int, tuple[sqlite3.Row, ...]]

    stored: sqlite3.Row | None

    new: frozenset[int]

    source_hash: str

    body: dict | None = None

    @property
    def pid(self) -> int:
        """
        定位内部简报作用域。

        @return 数据库项目 ID。
        """
        return self.project["id"]

    @property
    def key(self) -> str:
        """
        返回可公开的作用域名称。

        @return 匿名项目 key 或 global。
        """
        return self.project["project_key"]

    @property
    def name(self) -> str:
        """
        由本机项目表解析展示名称，不依赖供应商。

        @return 展示名。
        """
        return "全局" if self.pid == 1 else self.project["name"]

    @property
    def latest(self) -> int:
        """
        返回最近有效事实的发生时间，与入库时间无关。

        @return UTC 毫秒；空作用域为零。
        """
        return max((r["occurred_at"] for r in self.facts), default=0)

    @property
    def pending_global(self) -> bool:
        """
        读取随项目正式刷新保存的全局联动标记。

        @return 是否仍需刷新全局正文。
        """
        return self.stored is not None and bool(self.stored["pending_global"])

    def due(self, now: int) -> str | None:
        """
        用 ID 集差及正式整理时间判断节奏，不以活动条数的净增量判断。

        @param now 当前 UTC 毫秒。
        @return 正式触发依据，无新事实或未到阈值时为 None。
        """
        if len(self.new) >= MIN_NEW_FACTS:
            return "count"
        if not self.new:
            return None
        reference = self.stored["last_compacted_at"] if self.stored is not None else None
        if reference is None:
            reference = min(f["recorded_at"] for f in self.facts if f["id"] in self.new)
        return "interval" if now - reference >= DAY_MS else None


def _evidence_state(row: sqlite3.Row) -> tuple:
    """
    选择影响证据资格的稳定字段，不把读操作时间作为版本。

    @param row 关系、事件与会话连接行。
    @return 指纹的有序本地组成项。
    """
    return (row["id"], row["content_hash"], row["role"], row["current"], row["forgotten"],
            classify_sensitivity(row["excerpt"]), row["sid"], row["session_project"], row["session_digest"],
            row["thread_id"], row["state"] not in {"ready", "clean"}, row["session_sensitive"], row["job_sensitive"])


def collect_inputs(con: sqlite3.Connection, config: Config, now: int) -> dict[int, BriefInput]:
    """
    从 SQLite 获取全部可见作用域的当前输入，不读取任何原始线程或 Markdown。

    @param con 当前快照或命令锁保护下的连接。
    @param config 本轮可见性规则。
    @param now 用于 VALID 的统一 UTC 毫秒。
    @return 以内部项目 ID 索引的当前简报输入。
    """
    projects = enabled_projects(con, config)
    params = {"now": now, "pids": canonical_json([p["id"] for p in projects])}
    facts, evidence, baseline = defaultdict(list), defaultdict(list), defaultdict(set)

    for row in con.execute(f"""
        SELECT f.*, coalesce(j.reason='sensitive_evidence',0) AS job_sensitive
        FROM facts f LEFT JOIN distill_jobs j ON j.id=f.job_id
        WHERE ({VALID}) AND f.project_id IN (SELECT value FROM json_each(:pids))
          AND (f.project_id<>1 OR f.kind IN ('preference','rule'))
          AND NOT EXISTS(SELECT 1 FROM tombstones t WHERE t.project_id=f.project_id
                         AND t.target='fact' AND t.digest=f.digest)
        ORDER BY f.id
        """, params):
        facts[row["project_id"]].append(row)
    ids = canonical_json([f["id"] for group in facts.values() for f in group])
    for row in con.execute("""
        SELECT fe.fact_id,e.id,e.event_key,e.role,e.content_hash,e.current,e.excerpt,e.message_id,e.run_id,
          s.id AS sid,s.project_id AS session_project,s.digest AS session_digest,s.thread_id,s.state,
          EXISTS(SELECT 1 FROM tombstones t WHERE t.project_id=f.project_id AND t.target='event'
                 AND t.digest=e.event_key) AS forgotten,
          EXISTS(SELECT 1 FROM source_events other WHERE other.session_id=s.id AND other.current=1
                 AND (other.excerpt IS NULL OR instr(other.excerpt,?)>0)) AS session_sensitive,
          EXISTS(SELECT 1 FROM job_events je JOIN distill_jobs j ON j.id=je.job_id
                 WHERE je.event_id=e.id AND j.reason='sensitive_evidence') AS job_sensitive
        FROM fact_evidence fe JOIN facts f ON f.id=fe.fact_id JOIN source_events e ON e.id=fe.event_id
        LEFT JOIN sessions s ON s.id=e.session_id WHERE fe.fact_id IN (SELECT value FROM json_each(?))
        ORDER BY fe.fact_id,e.id
        """, (REDACTED, ids)):
        evidence[row["fact_id"]].append(row)

    stored = {}
    if schema_version(con) >= 2:
        stored = {row["project_id"]: row for row in con.execute("SELECT * FROM briefs")}
        for pid, fact_id in con.execute("SELECT project_id,fact_id FROM brief_baseline"):
            baseline[pid].add(fact_id)
    result = {}
    for project in projects:
        pid = project["id"]
        rows = tuple(facts[pid])
        proof = {f["id"]: tuple(evidence[f["id"]]) for f in rows}
        fact_state = [([f[k] for k in ("id", "digest", "kind", "origin", "valid_from", "valid_to", "expires_at",
                                       "occurred_at", "recorded_at", "job_sensitive")],
                       [_evidence_state(e) for e in proof[f["id"]]]) for f in rows]
        result[pid] = BriefInput(project, rows, proof, stored.get(pid), frozenset(proof) - baseline[pid],
                                 digest([2, tuple(project), fact_state]))
    for item in result.values():
        if item.pid != 1:
            item.body = _ready_body(item)
    overall = result.get(1)
    if overall is not None:
        active = active_projects(result)
        overall.source_hash = digest([overall.source_hash, [(p.key, p.source_hash, digest(p.body)) for p in active]])
        overall.body = _ready_body(overall)
        visible = {p.key for p in active}
        if overall.body is not None and any(row["project"] not in visible for row in overall.body["workstreams"]):
            overall.body = None
    return result


def _ready_body(item: BriefInput) -> dict | None:
    """
    仅解码与当前有效输入匹配并且不待联动的 SQLite 正文。

    @param item 已计算指纹的作用域。
    @return 当前简报正文或 None。
    """
    row = item.stored
    if row is None or item.pending_global or row["source_hash"] != item.source_hash:
        return None
    return json.loads(row["brief_json"])


def active_projects(inputs: dict[int, BriefInput]) -> list[BriefInput]:
    """
    沿最近有效事实排序，保留仍有效的历史项目。

    @param inputs 当前可见的全部作用域。
    @return 非全局且有有效事实的项目。
    """
    return sorted((p for p in inputs.values() if p.pid != 1 and p.facts), key=lambda p: (-p.latest, p.key))


def _priority(row: sqlite3.Row) -> tuple:
    """
    对内容并列时先用人工和直接审核记录，再稳定按时间和身份排序。

    @param row 当前事实行。
    @return 本地合成的升序排序键。
    """
    return (row["origin"] != "manual", row["origin"] == "rule_only", -row["occurred_at"], -row["id"])


def clip_section(text: str, limit: int) -> str:
    """
    优先保留完整句子；仅在首句超限时保留带省略号的安全分句，不截断标识符。

    @param text 栏目原文。
    @param limit 包含引号和转义的单栏字节上限。
    @return 满足预算的正文、明确省略的片段或安全占位。
    """
    if conservative_units(canonical_json(text)) <= limit:
        return text

    sentence = fragment = ""
    for boundary in SECTION_BREAK.finditer(text):
        head = text[:boundary.end()].rstrip()
        if not head:
            continue
        size = conservative_units(canonical_json(head))
        if size > limit:
            break

        end = len(head)
        if end < len(text) and SECTION_TOKEN.fullmatch(text[end - 1]) and SECTION_TOKEN.fullmatch(text[end]):
            continue
        if boundary[0] in "。！？\n":
            sentence = head
        elif size + conservative_units("…") <= limit:
            fragment = head + "…"

    return sentence or fragment or (EMPTY_SECTION if conservative_units(canonical_json(EMPTY_SECTION)) <= limit else "")


def project_projection(rows, *, section_bytes: int = 720) -> tuple[dict[str, str], bool]:
    """
    按固定栏目合成简报；首条事实单独超限时仍保留有界前缀。

    @param rows 已限定可见性和用途的事实行。
    @param section_bytes 单栏规范 JSON 的最大字节数。
    @return 四栏正文及是否因预算缩短或省略内容。
    """
    rows = sorted(rows, key=_priority)
    used, body = set(), {}
    clipped = False

    for key, kinds in zip(PROJECT_SECTIONS, PROJECT_KINDS):
        lines = []
        for row in rows:
            if row["id"] in used or row["kind"] not in kinds:
                continue
            text = row["body"]
            if conservative_units(canonical_json("\n".join([*lines, text]))) > section_bytes:
                if not lines:
                    lines.append(clip_section(text, section_bytes))
                    used.add(row["id"])
                    clipped = True
                continue
            lines.append(text)
            used.add(row["id"])
        body[key] = "\n".join(lines) or EMPTY_SECTION

    if rows and body["position"] == EMPTY_SECTION:
        body["position"] = f"当前有 {len(rows)} 条有效记录。"
    return body, clipped or len(used) < len(rows)


def _local_project_brief(rows) -> CompactResult:
    """
    按整份 JSON 预算合成四栏，先给每栏首条完整事实，再按优先级追加。

    @param rows 当前项目的有效事实行。
    @return 不含残缺事实的本地简报；有未容纳的事实时标记受限。
    """
    rows = sorted(rows, key=_priority)
    sections = tuple(zip(PROJECT_SECTIONS, PROJECT_KINDS))
    body = dict.fromkeys(PROJECT_SECTIONS, EMPTY_SECTION)
    if rows:
        body["position"] = f"当前有 {len(rows)} 条有效记录。"
    used, filled = set(), set()

    def append_fact(key, row):
        """
        仅在追加完整事实后仍符合项目总预算时保留变更。

        @param key 待追加的栏目。
        @param row 尚未入栏的有效事实。
        @return 是否保留完整事实。
        """
        previous, text = body[key], row["body"]
        body[key] = previous + "\n" + text if key in filled else text
        if conservative_units(canonical_json(body)) > PROJECT_BRIEF_BYTES:
            body[key] = previous
            return False
        used.add(row["id"])
        filled.add(key)
        return True

    for key, kinds in sections:
        first = next((row for row in rows if row["kind"] in kinds and row["id"] not in used), None)
        if first is not None:
            append_fact(key, first)

    for row in rows:
        if row["id"] in used:
            continue
        key = next(key for key, kinds in sections if row["kind"] in kinds)
        if not append_fact(key, row):
            break
    return CompactResult(canonical_json(body), limited=len(used) < len(rows))


def _work_summary(body: dict) -> str:
    """
    制作不截断路径或版本的 480B 主线正文。

    @param body 当前项目简报或安全投影。
    @return 完整可容纳的条目，缺少内容时为固定占位。
    """
    lines = []
    for key in ("position", "deliverables", "open_items", "architecture"):
        if body[key] == EMPTY_SECTION:
            continue
        for entry in body[key].splitlines():
            if conservative_units("\n".join([*lines, entry])) <= 480:
                lines.append(entry)
    return "\n".join(lines) or EMPTY_SECTION


def display_global(body: dict, names: dict[str, str]) -> dict:
    """
    为全局主线添加本地名称，保留对外协议的其他字段。

    @param body 内库简报正文。
    @param names 当前可见项目 key 到完整展示名的映射。
    @return 包含展示名的查询正文。
    """
    return {"preferences": body["preferences"], "workstreams": [
        {**entry, "project_name": names[entry["project"]]} for entry in body["workstreams"]]}


def fit_global(result: CompactResult, names: dict[str, str]) -> CompactResult:
    """
    为查询元数据和本地完整项目名预留空间，只按整条主线删减。

    @param result 已校验的本地或外部全局结果。
    @param names 当前活跃项目的名称映射。
    @return 满足读取预算的规范简报。
    """
    body = json.loads(result.brief_json)
    if conservative_units(canonical_json(display_global(body, names))) <= GLOBAL_DISPLAY_BYTES:
        return result
    while conservative_units(canonical_json(display_global(body, names))) > GLOBAL_DISPLAY_BYTES:
        body["workstreams"].pop()
    return CompactResult(canonical_json(body), limited=True)


def local_brief(item: BriefInput, projects: list[BriefInput]) -> CompactResult:
    """
    从同一作用域的当前真相源生成本地简报，不作推测或自动淘汰。

    @param item 当前项目或全局作用域。
    @param projects 全部当前可见的活跃项目。
    @return 规范、稳定且有界的 SQLite 正文。
    """
    if item.pid != 1:
        return _local_project_brief(item.facts)
    lines = []
    for row in sorted(item.facts, key=_priority):
        if conservative_units(canonical_json("\n".join([*lines, row["body"]]))) <= 720:
            lines.append(row["body"])
    body = {"preferences": "\n".join(lines) or EMPTY_SECTION, "workstreams": []}
    for project in projects:
        summary = _work_summary(project.body or project_projection(project.facts)[0])
        body["workstreams"].append({"project": project.key, "summary": summary})
        if conservative_units(canonical_json(body)) > GLOBAL_BRIEF_BYTES:
            body["workstreams"].pop()
    limited = len(lines) < len(item.facts) or len(body["workstreams"]) < len(projects)
    return fit_global(CompactResult(canonical_json(body), limited=limited), {p.key: p.name for p in projects})


def public_brief(item: BriefInput | None, projects: list[BriefInput], config: Config, *,
                 entries: bool = False, warning: dict | None = None, migration_required: bool = False) -> dict:
    """
    生成只读公开结果，固定保留正式正文、项目完整名称与健康提示。

    @param item 目标作用域；被排除的默认全局正文为 None。
    @param projects 可见活跃项目入口。
    @param config 展示时区。
    @param entries 是否包含默认模式的项目入口。
    @param warning 轻量健康警告，健康时为 None。
    @param migration_required 是否尚未执行 v2 迁移。
    @return 计入尾换行仍不超过 12000B 的结果。
    """
    global_scope = item is None or item.pid == 1
    row = item.stored if item and item.body is not None else None
    has_input = item is not None and bool(item.facts or global_scope and projects)
    body = item.body if row is not None else None
    data = {"scope": "global" if global_scope else "project", "project": item.key if item else "global",
            "project_name": item.name if item else "全局", "state": "ready" if row else "pending" if has_input else "empty",
            "mode": row["mode"] if row else None, "provider": row["provider"] if row else None,
            "generated_at": iso_time(row["generated_at"], config.tz) if row else None,
            "last_compacted_at": iso_time(item.stored["last_compacted_at"], config.tz) if item and item.stored else None,
            "active_facts": len(item.facts) if item else 0, "new_active": len(item.new) if item else 0,
            "limited": bool(row and row["limited"]), "fallback_reason": row["fallback_reason"] if row else None,
            "brief": display_global(body, {p.key: p.name for p in projects}) if global_scope and body is not None else body}
    if global_scope:
        data["active_projects"] = len(projects)
    if migration_required:
        data["migration_required"] = True
    if warning:
        data["health_warning"] = warning
    if entries:
        listing = []
        for p in projects[:PROJECT_ENTRIES]:
            summary = p.body["position"].splitlines()[0] if p.body else None
            listing.append({"project": p.key, "project_name": p.name, "state": "ready" if p.body else "pending",
                            "active_facts": len(p.facts), "latest_time": iso_time(p.latest, config.tz),
                            "summary": clip_bytes(summary, 237) + "…" if summary and conservative_units(summary) > 240 else summary})
        data.update(projects=listing, truncated=len(projects) > len(listing))
        if conservative_units(canonical_json(data)) + 1 > BRIEF_RESPONSE_BYTES:
            data["truncated"] = True
            for entry in reversed(listing):
                if entry["summary"] is not None:
                    entry["summary"] = None
                if conservative_units(canonical_json(data)) + 1 <= BRIEF_RESPONSE_BYTES:
                    break
            while conservative_units(canonical_json(data)) + 1 > BRIEF_RESPONSE_BYTES:
                listing.pop()
    return data


def brief_status(con: sqlite3.Connection, config: Config, now: int) -> dict:
    """
    汇总可见简报和当前降级原因，不把历史失败算作现存正文。

    @param con 独立记忆库只读连接。
    @param config 当前可见性及展示时区。
    @param now UTC 毫秒。
    @return 项目待处理数、全局状态和当前原因分布。
    """
    inputs = collect_inputs(con, config, now)
    projects = active_projects(inputs)
    overall = inputs.get(1)
    ready = [p for p in inputs.values() if p.body is not None]
    return {"projects_ready": sum(p.body is not None for p in projects),
            "projects_pending": sum(p.body is None for p in projects),
            "projects_due": sum(p.due(now) is not None for p in projects),
            "global_state": public_brief(overall, projects, config)["state"],
            "global_pending": bool(overall and overall.pending_global),
            "fallback_reasons": dict(Counter(p.stored["fallback_reason"] for p in ready if p.stored["fallback_reason"]))}
