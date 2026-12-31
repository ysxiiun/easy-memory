"""
简报当前输入、确定性正文、失效判断及有界只读输出。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace

from .config import Config
from .database import bump_revision, invalidate_briefs
from .facts import VALID, enabled_projects
from .models import (
    BRIEF_RESPONSE_BYTES, GLOBAL_BRIEF_BYTES, GLOBAL_DISPLAY_BYTES, PROJECT_BRIEF_BYTES,
    PROJECT_ENTRIES, WORKSTREAM_SUMMARY_BYTES, CompactResult, Kind, recency_key,
)
from .preprocess import REDACTED, classify_sensitivity, extract_entities
from .schema import schema_version
from .util import DAY_MS, as_datetime, canonical_json, clip_bytes, conservative_units, digest, iso_time, normalize_text
from .validation import (
    EMPTY_SECTION, PROJECT_SECTIONS, THEME_LINE, THEME_PREFIX, TRANSIENT, global_summary_noise, profile_text,
    statement_key, summary_sentences,
)

MIN_NEW_FACTS = 10
PROJECT_COOLDOWN_MS = 2 * 3_600_000
BRIEF_WINDOW_MS = 21 * DAY_MS
BRIEF_POLICY = "dualtrack-v4"
GLOBAL_HASH_VERSION = "g1"
FACT_STATE_FIELDS = ("id", "digest", "kind", "origin", "valid_from", "valid_to", "expires_at",
                     "occurred_at", "recorded_at", "job_sensitive")
HISTORICAL_VALID = """f.status IN ('active','expired','superseded') AND f.recorded_at<=:now AND f.valid_from<=:now
                      AND (f.valid_to IS NULL OR f.valid_to>:now) AND (f.expires_at IS NULL OR f.expires_at>:now)
                      AND (f.retired_at IS NULL OR f.retired_at>:now)"""
PROFILE_LOCAL = re.compile(r"本(?:项目|仓|模块)|该(?:项目|仓|模块)|当前(?:项目|仓|模块)|项目内|仅限此|\bthis (?:project|repo(?:sitory)?|module)\b", re.I)
CROSS_PROJECT = re.compile(
    r"(?:所有(?:的)?|任何|每个|各个|任意|不同)(?:项目|仓库|会话|对话|回复)|跨(?:项目|仓库|会话)"
    r"|(?:全局|通用)(?:规则|规范|约束)|(?:以后|今后)(?:都|一律)(?:用|使用)?[^，。；]{0,12}(?:回复|沟通)"
    r"|\b(?:all|every|any|across)\s+(?:projects?|repos(?:itories)?|conversations?|responses?)\b", re.I,
)
THEME_SUBJECT = re.compile(r"^(?P<label>[\u4e00-\u9fff]{2,10}?)(?=已(?:完成|预约|提交|取消)|仍待|尚未|仍需|当前)")
THEME_GENERIC = {"任务", "待办", "下一步", "已完成", "已取消", "已关闭", "已解决", "已结案", "已闭环",
                 "状态", "说明", "决定", "结论", "日志", "交付", "规范", "偏好", "备注", "date", "status", "todo", "error"}
SECTION_BREAK = re.compile(r"[。！？\n；： \t]")
SECTION_TOKEN = re.compile(r"[A-Za-z0-9._:/-]")
OPEN_TASK = re.compile(
    r"尚未|还未|仍未|暂未|还没|没有(?:完成|关闭|解决|取消)|未(?:完成|关闭|解决|取消|处理)"
    r"|仍(?:待|需)|待(?:确认|补交|处理|跟进|验收|解决|完成)|有待|下一步|待办|是否(?:已)?(?:完成|解决|关闭|取消)"
    r"|\b(?:not (?:yet )?(?:done|completed|closed|resolved)|still pending|to[- ]?do|next step)\b", re.I,
)
CLOSED_TASK = re.compile(
    r"已(?:经)?(?:全部|正式)?(?:完成|取消|关闭|解决|结案|闭环|终止)|(?:状态|结论)\s*[:：]\s*(?:完成|取消|关闭|解决|结案|闭环)"
    r"|\b(?:already (?:completed|cancelled|canceled|closed|resolved)|status\s*:\s*(?:done|closed|completed|canceled))\b", re.I,
)
UNCERTAIN_CLOSE = re.compile(r"[?？]|是否|若|如果|可能|预计|拟|尚需|(?:[尚仍并]?未|并?不|没(?:有)?)\s*已|\b(?:if|might|maybe|whether)\b", re.I)
TASK_CODE = re.compile(r"(?<![\w/-])[A-Z][A-Z0-9]{1,15}-[0-9]+(?![A-Za-z0-9_/-])", re.ASCII)
CLOSED_PREFIX = re.compile(r"^【(?:已完成|已取消|已关闭|已解决|已结案|已闭环|已终止)】\s*")
TASK_TITLE_PREFIX = re.compile(r"^(?:待办|任务)(?:\s*[:：]\s*|\s+)")
TASK_LABEL = re.compile(r"^【(?:任务|待办)[:：](?P<title>[^】]+)】")


def _task_closed(text: str) -> bool:
    """
    仅接受无明显否定、疑问、假设或待办信号的明确关闭状态。

    @param text 当前事实的清洁正文。
    @return 是否存在可核实的明确任务闭环。
    """
    prefix = CLOSED_PREFIX.match(text)
    if not prefix and not CLOSED_TASK.search(text):
        return False
    status = TASK_TITLE_PREFIX.sub("", text[prefix.end():] if prefix else text, count=1)
    if label := TASK_LABEL.match(status):
        status = label["title"] + status[label.end():]
    return not OPEN_TASK.search(status) and not UNCERTAIN_CLOSE.search(status)


def _task_identity(text: str) -> tuple[str, str] | None:
    """
    仅从唯一工单号或显式完整任务标题建立同任务关系，主题名本身不作为标识。

    @param text 可追踪任务的清洁正文。
    @return 可在同一项目内比较的规范标识，证据不足时为 None。
    """
    codes = set(TASK_CODE.findall(text))
    if codes:
        return ("code", next(iter(codes))) if len(codes) == 1 else None
    closed = CLOSED_PREFIX.match(text)
    if closed:
        text = text[closed.end():]
    if label := TASK_LABEL.match(text):
        title = label["title"]
    elif closed or TASK_TITLE_PREFIX.match(text):
        title = re.split(r"[。！？!?；;\n]", TASK_TITLE_PREFIX.sub("", text, count=1), maxsplit=1)[0]
    else:
        return None
    return ("title", key) if (key := statement_key(title)) else None


def _brief_rows(rows, now: int) -> tuple:
    """
    先解析同一任务的明确状态，再从当前有效事实派生简报活跃窗口。

    @param rows 同一项目内通过 VALID 和遗忘检查的事实行。
    @param now 当前 UTC 毫秒。
    @return 保留原有事实顺序的简报输入，不修改底表。
    """
    latest_tasks, omitted = set(), set()
    for row in sorted(rows, key=lambda f: (f["occurred_at"], f["recorded_at"], f["id"]), reverse=True):
        if row["kind"] not in {Kind.TASK, Kind.NOTE, Kind.INCIDENT}:
            continue
        closed = _task_closed(row["body"])
        pending = not closed and (row["kind"] == Kind.TASK or OPEN_TASK.search(row["body"]))
        if (closed or pending) and (identity := _task_identity(row["body"])) is not None:
            if identity in latest_tasks:
                omitted.add(row["id"])
            latest_tasks.add(identity)
        if not pending and row["occurred_at"] < now - BRIEF_WINDOW_MS:
            omitted.add(row["id"])
    return tuple(row for row in rows if row["id"] not in omitted)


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

    snapshot_hash: str

    body: dict | None = None

    project_names: dict[str, str] | None = None

    has_project_inputs: bool = False

    global_dirty: bool = False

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
        读取随项目正文实际更新持久化的待刷新标记，不用于拒读。

        @return 是否尚有待全局消费的已提交变更。
        """
        return self.stored is not None and bool(self.stored["pending_global"])

    @property
    def has_input(self) -> bool:
        """
        统一判断项目事实或全局项目入口是否仍有有效输入。

        @return 作用域是否非空。
        """
        return bool(self.facts) or self.has_project_inputs

    @property
    def formal(self) -> bool:
        """
        区分可服务的正式正文与临时草稿，不以当前输入是否匹配代替。

        @return 是否有可服务的正式正文。
        """
        return self.body is not None and self.stored["mode"] != "provisional"

    @property
    def matches_input(self) -> bool:
        """
        判断已存正文是否依然对应当下材料，不代表可以直接外发。

        @return 当前输入和正文指纹是否一致。
        """
        return self.stored is not None and self.stored["source_hash"] == self.source_hash

    @property
    def last_compacted_at(self) -> int | None:
        """
        查询上次正式提交时间，显式失效也不清除这段历史。

        @return 已记录的 UTC 毫秒，未曾正式提交时为 None。
        """
        return self.stored["last_compacted_at"] if self.stored is not None else None

    def due(self, now: int) -> str | None:
        """
        用 ID 集差及正式整理时间判断项目节奏；数量满足时优先于时间触发。

        @param now 当前 UTC 毫秒。
        @return 正式触发依据，无新事实或未到阈值时为 None。
        """
        if not self.new:
            return None
        last = self.last_compacted_at
        if len(self.new) >= MIN_NEW_FACTS and (last is None or now - last >= PROJECT_COOLDOWN_MS):
            return "count"

        reference = last if last is not None else min(f["recorded_at"] for f in self.facts if f["id"] in self.new)
        return "interval" if now - reference >= DAY_MS else None

    def global_trigger(self, config: Config, now: int, *, force: bool = False, project_may_change: bool = False) -> str:
        """
        依据当地自然日和实质变化判断全局整理，允许预演估计先行项目对全局的影响。

        @param config 自然日使用的生效时区。
        @param now 本轮调度 UTC 毫秒。
        @param force 是否强刷全局作用域。
        @param project_may_change 预演中先处理的项目是否可能提供新正式正文。
        @return 当前全局触发标签。
        """
        if not self.has_input:
            return "empty"
        if force:
            return "force"
        last = self.last_compacted_at
        if last is None:
            return "initial"
        if (self.global_dirty or project_may_change) and as_datetime(now, config.tz).date() > as_datetime(last, config.tz).date():
            return "daily"
        return "not_due"


def _evidence_state(row: sqlite3.Row) -> tuple:
    """
    只取直接证据的稳定组成项，会话摘要、忙闲及间接敏感信号留给外发复核。

    @param row 关系、事件与会话连接行。
    @return 指纹的有序本地组成项。
    """
    return (row["id"], row["content_hash"], row["role"], row["current"], row["forgotten"],
            classify_sensitivity(row["excerpt"]), row["sid"], row["session_project"], row["thread_id"], row["job_sensitive"])


def _selected_facts(con: sqlite3.Connection, pids: str, now: int, *, historical: bool = False) -> dict[int, tuple]:
    """
    按有效性、遗忘和活跃窗口选择简报事实；旧格式全局摘要可用历史时点估计材料变化。

    @param con 当前 SQLite 快照。
    @param pids 可见内部项目 ID 的 JSON 数组。
    @param now 当前或上次正式整理的 UTC 毫秒。
    @param historical 是否按双时间轴回看历史有效事实。
    @return 按作用域分组的简报输入。
    """
    validity = HISTORICAL_VALID if historical else VALID
    facts = defaultdict(list)
    for row in con.execute(f"""
        SELECT f.*, coalesce(j.reason='sensitive_evidence',0) AS job_sensitive
        FROM facts f LEFT JOIN distill_jobs j ON j.id=f.job_id
        WHERE ({validity}) AND f.project_id IN (SELECT value FROM json_each(:pids))
          AND (f.project_id<>1 OR f.kind IN ('preference','rule'))
          AND NOT EXISTS(SELECT 1 FROM tombstones t WHERE t.project_id=f.project_id
                         AND t.target='fact' AND t.digest=f.digest)
        ORDER BY f.id
        """, {"now": now, "pids": pids}):
        facts[row["project_id"]].append(row)
    return {pid: _brief_rows(rows, now) for pid, rows in facts.items()}


def _global_materials(overall: BriefInput, projects: list[BriefInput]) -> tuple:
    """
    只比较显式全局事实、活跃项目集合和有效画像，项目正式更新另由持久标记表达。

    @param overall 显式全局作用域。
    @param projects 本轮可见活跃项目。
    @return 不随项目阅读时间和活跃顺序变化的全局材料。
    """
    return ([(f["id"], f["digest"]) for f in overall.facts], sorted(p.key for p in projects),
            sorted((f["kind"], f["body"]) for f in profile_rows(overall, projects)))


def _legacy_scope_hash(overall: BriefInput, projects: list[BriefInput]) -> str:
    """
    仅在旧正文省略主线时重算旧版摘要，区分当时已排除和仅裁掉了主线的项目。

    @param overall 上次正式整理时的显式全局材料。
    @param projects 某个待核实的旧版活跃项目集合，沿用旧排序。
    @return 可与存量 0.3.2 摘要比较的指纹，不用于本轮内容或外发判断。
    """
    def legacy_project(item: BriefInput) -> str:
        """
        按旧版入参次序重建一个作用域的指纹。

        @param item 上次整理时的事实与目前可核实的关联证据。
        @return 旧版作用域指纹。
        """
        state = []
        for fact in item.facts:
            proofs = []
            for row in item.evidence[fact["id"]]:
                stable = _evidence_state(row)
                proofs.append((*stable[:8], row["session_digest"], stable[8], row["state"] not in {"ready", "clean"},
                               row["session_sensitive"], stable[-1]))
            state.append(([fact[key] for key in FACT_STATE_FIELDS], proofs))
        return digest([2, "dualtrack-v3", tuple(item.project), state])

    children = []
    for project in projects:
        key = legacy_project(project)
        stored = project.stored
        body = json.loads(stored["brief_json"]) if stored is not None and stored["source_hash"] == key else None
        children.append((project.key, key, digest(body)))
    return digest([legacy_project(overall), children])


def global_visibility_scope(con: sqlite3.Connection, visible: set[int]) -> tuple[str, list[int]]:
    """
    绑定可能贡献过全局材料的隐藏项目；从未有事实的项目不影响已有正文。

    @param con 当前 SQLite 快照。
    @param visible 当前可用的内部项目 ID。
    @return 现有全局指纹的可见性前缀和被排除的项目 ID。
    """
    hidden = [pid for (pid,) in con.execute("""
        SELECT p.id FROM projects p WHERE p.id<>1 AND EXISTS(SELECT 1 FROM facts f WHERE f.project_id=p.id)
        ORDER BY p.id
        """) if pid not in visible]
    return GLOBAL_HASH_VERSION + digest(hidden)[:31], hidden


def collect_inputs(con: sqlite3.Connection, config: Config, now: int) -> dict[int, BriefInput]:
    """
    从 SQLite 获取全部可见作用域的当前输入，不读取任何原始线程或 Markdown。

    @param con 当前快照或命令锁保护下的连接。
    @param config 本轮可见性规则。
    @param now 用于事实有效性和简报窗口的统一 UTC 毫秒。
    @return 以内部项目 ID 索引的当前简报输入。
    """
    projects = enabled_projects(con, config)
    visible_ids = {p["id"] for p in projects}
    pids = canonical_json(sorted(visible_ids))
    evidence, baseline, stored = defaultdict(list), defaultdict(set), {}
    if schema_version(con) >= 2:
        stored = {row["project_id"]: row for row in con.execute("SELECT * FROM briefs")}
        for pid, fact_id in con.execute("SELECT project_id,fact_id FROM brief_baseline"):
            baseline[pid].add(fact_id)

    selected = _selected_facts(con, pids, now)
    global_row = stored.get(1)
    old = global_row["source_hash"] if global_row is not None else None
    legacy = bool(old and not old.startswith(GLOBAL_HASH_VERSION) and global_row["last_compacted_at"] is not None)
    history = {}
    if legacy:
        # 裁剪后的旧正文不一定列出当时全部项目，回看仍登记为启用的项目以识别当前的排除变化。
        history_pids = canonical_json([pid for (pid,) in con.execute("SELECT id FROM projects WHERE enabled=1")]) if global_row["limited"] else pids
        history = _selected_facts(con, history_pids, global_row["last_compacted_at"], historical=True)
    ids = canonical_json(sorted({f["id"] for groups in (selected, history) for pid, group in groups.items()
                                 if pid in visible_ids for f in group}))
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

    result = {}
    for project in projects:
        pid = project["id"]
        rows = selected.get(pid, ())
        proof = {f["id"]: tuple(evidence[f["id"]]) for f in rows}
        fact_state = [([f[key] for key in FACT_STATE_FIELDS], [_evidence_state(e) for e in proof[f["id"]]]) for f in rows]
        checksum = digest([BRIEF_POLICY, tuple(project), fact_state])
        item = result[pid] = BriefInput(project, rows, proof, stored.get(pid), frozenset(proof) - baseline[pid],
                                        checksum, checksum)
        if pid != 1:
            item.body = _ready_body(item)

    overall = result.get(1)
    if overall is None:
        return result

    active = active_projects(result)
    overall.has_project_inputs = bool(active)
    overall.project_names = {p.key: p.name for p in result.values() if p.pid != 1}
    scope, hidden = global_visibility_scope(con, visible_ids)
    materials = _global_materials(overall, active)
    overall.source_hash = scope + digest(materials)[:31]
    overall.snapshot_hash = digest([overall.snapshot_hash, overall.source_hash, [
        (p.key, p.source_hash, p.body if p.formal and p.matches_input else None) for p in active]])
    overall.body = _ready_body(overall)
    if overall.body is not None and (
            any(row["project"] not in overall.project_names for row in overall.body["workstreams"])
            or (hidden and not old.startswith(scope) and _hidden_profile(con, hidden, now, global_row["generated_at"]))):
        overall.body = None

    overall.global_dirty = overall.pending_global or overall.body is None or set(overall.evidence) != baseline[1]
    if not overall.global_dirty and legacy:
        listed = {row["project"] for row in overall.body["workstreams"]}
        active_keys = set(materials[1])
        limited = bool(global_row["limited"])
        overall.global_dirty = bool(listed - active_keys or (not limited and active_keys - listed))
        if not overall.global_dirty:
            prior = {pid: replace(item, facts=rows, evidence={f["id"]: evidence[f["id"]] for f in rows})
                     for pid, item in result.items() if (rows := history.get(pid, ())) or pid == 1}
            prior_projects = active_projects(prior)
            overall.global_dirty = materials != _global_materials(prior[1], prior_projects)
            if limited and not overall.global_dirty:
                if any(rows for pid, rows in history.items() if pid not in visible_ids):
                    overall.global_dirty = old != _legacy_scope_hash(prior[1], prior_projects)
                elif active_keys - listed:
                    represented = [p for p in prior_projects if p.key in listed]
                    overall.global_dirty = old == _legacy_scope_hash(prior[1], represented)
    elif not overall.global_dirty and old.startswith(GLOBAL_HASH_VERSION):
        # 可见范围签名只保护隐私，未影响实际材料的排除改动不触发正式刷新。
        overall.global_dirty = old[-31:] != overall.source_hash[-31:]
    return result


def _hidden_profile(con: sqlite3.Connection, hidden: list[int], now: int, generated_at: int) -> bool:
    """
    保守识别排除项目在当前或正文生成时存在的画像材料，包括已自然老化的历史贡献。

    @param con 当前 SQLite 快照。
    @param hidden 已禁用或已被可见性规则排除的内部项目 ID。
    @param now 当前 UTC 毫秒。
    @param generated_at 正文生成的 UTC 毫秒。
    @return 是否无法排除该正文依赖隐藏项目的偏好或规则。
    """
    history = HISTORICAL_VALID.replace(":now", ":generated")
    return con.execute(f"""
        SELECT 1 FROM facts f WHERE project_id IN (SELECT value FROM json_each(:hidden))
          AND kind IN ('preference','rule') AND (({VALID}) OR ({history})) LIMIT 1
        """, {"hidden": canonical_json(hidden), "now": now, "generated": generated_at}).fetchone() is not None


def _ready_body(item: BriefInput) -> dict | None:
    """
    保留非空作用域的合法正式正文，只有临时稿必须继续匹配当前输入。

    @param item 已计算有效输入及指纹的作用域。
    @return 基础结构完整的简报正文或 None。
    """
    row = item.stored
    if row is None or row["brief_json"] is None or not item.has_input:
        return None
    if row["mode"] == "provisional" and not item.matches_input:
        return None
    try:
        body = json.loads(row["brief_json"])
    except (TypeError, ValueError):
        return None
    if not isinstance(body, dict):
        return None
    if item.pid == 1:
        work = body.get("workstreams")
        if (isinstance(body.get("preferences"), str) and isinstance(work, list)
                and all(isinstance(entry, dict) and isinstance(entry.get("project"), str)
                        and isinstance(entry.get("summary"), str) for entry in work)):
            return body
    elif all(isinstance(body.get(key), str) for key in PROJECT_SECTIONS):
        return body
    return None


def clear_empty_briefs(con: sqlite3.Connection, inputs: Iterable[BriefInput]) -> bool:
    """
    落实已确认的零输入，不让旧正文在后来重新有输入时复活。

    @param con 当前写事务。
    @param inputs 已采集且需要核对归零的作用域。
    @return 是否清除了任一存量正文或全局待刷新标记。
    """
    empty = {item.pid for item in inputs if not item.has_input and item.stored is not None
             and (item.stored["brief_json"] is not None or item.pending_global)}
    if not empty:
        return False
    invalidate_briefs(con, empty, include_global=False)
    if 1 in empty:
        con.execute("UPDATE briefs SET pending_global=0 WHERE project_id=1")
    bump_revision(con)
    return True


def active_projects(inputs: dict[int, BriefInput]) -> list[BriefInput]:
    """
    沿最近有效事实排序，保留仍有效的历史项目。

    @param inputs 当前可见的全部作用域。
    @return 非全局且有有效事实的项目。
    """
    return sorted((p for p in inputs.values() if p.pid != 1 and p.facts), key=lambda p: recency_key(p.latest, p.key))


def _priority(row: sqlite3.Row) -> tuple:
    """
    对内容并列时先用人工和直接审核记录，再稳定按时间和身份排序。

    @param row 当前事实行。
    @return 本地合成的升序排序键。
    """
    return (row["origin"] != "manual", row["origin"] == "rule_only", -row["occurred_at"], -row["id"])


def profile_rows(overall: BriefInput, projects: list[BriefInput], *, qualified: dict[int, list[dict]] | None = None) -> list:
    """
    以有效真人关联选择长期偏好和跨项目规则，不要求候选复述证据原句。显式全局事实优先。

    @param overall 显式全局作用域，不合并各项目的事实基线。
    @param projects 本轮可见的活跃项目。
    @param qualified 外发时按原项目提供已通过完整隐私检查的事实，None 表示本地视图。
    @return 去重后的事实，保留内部 project_id 以关联原证据。
    """
    rows = []
    for item in (overall, *projects):
        for row in item.facts if qualified is None else qualified.get(item.pid, ()):
            kind, text = row["kind"], row["body"]
            if kind not in {Kind.PREFERENCE, Kind.RULE}:
                continue
            if item.pid == 1:
                rows.append(row)
                continue
            if PROFILE_LOCAL.search(text) or TRANSIENT.search(text):
                continue
            if kind == Kind.RULE and not CROSS_PROJECT.search(text):
                continue

            for proof in item.evidence[row["id"]]:
                if not proof["current"] or proof["forgotten"] or classify_sensitivity(proof["excerpt"]):
                    continue
                if row["origin"] == "manual" and proof["role"] == "manual" and proof["sid"] is None:
                    rows.append(row)
                    break
                if proof["role"] == "user" and proof["session_project"] == item.pid:
                    rows.append(row)
                    break

    unique = {}
    for row in sorted(rows, key=lambda f: (f["project_id"] != 1, -f["occurred_at"], f["id"])):
        unique.setdefault((row["kind"], normalize_text(row["body"])), row)
    return list(unique.values())


def _project_section(row) -> str:
    """
    选择事实栏目，将明确闭环的任务与真正的未闭环事项分开。

    @param row 已符合简报资格的事实行。
    @return 项目协议中的固定栏目键。
    """
    kind = row["kind"]
    if kind == Kind.TASK:
        return "deliverables" if _task_closed(row["body"]) else "open_items"
    if kind in {Kind.NOTE, Kind.INCIDENT}:
        if OPEN_TASK.search(row["body"]) and not _task_closed(row["body"]):
            return "open_items"
        return "position" if kind == Kind.NOTE else "deliverables"
    return "architecture"


def _theme_groups(rows) -> list[tuple[str | None, list[tuple]]]:
    """
    按近期事实识别显式主题、短主语或句首代码实体；信号不足时不启用主题模式。

    @param rows 同一项目且已应用窗口的事实行。
    @return 按最新业务时间排列的主题组；不能归组的事实各自独立。
    """
    groups, ordered = {}, []
    for row in sorted(rows, key=lambda f: (-f["occurred_at"], -f["recorded_at"], -f["id"])):
        text = row["body"]
        first = text.splitlines()[0]
        explicit = THEME_LINE.fullmatch(first) or THEME_PREFIX.fullmatch(first)
        label, detail = None, text
        if explicit and not explicit["detail"].startswith("[本地路径]"):
            label = explicit["label"].strip()
            detail = text[explicit.start("detail"):]
        elif subject := THEME_SUBJECT.match(first):
            label = subject["label"]
        else:
            first_word = re.match(r"[A-Za-z][A-Za-z0-9_.-]+(?=\s*(?:已|仍|尚|当前|需))", first)
            if first_word and normalize_text(first_word[0]) in extract_entities(first):
                label = first_word[0]

        key = normalize_text(label) if label else None
        if not key or key in THEME_GENERIC:
            ordered.append((None, [(row, text)]))
        elif key in groups:
            groups[key].append((row, detail))
        else:
            groups[key] = [(row, detail)]
            ordered.append((label, groups[key]))
    return ordered if len(groups) >= 2 else []


def _theme_details(entries, *, summary: bool = False) -> dict[str, list[str]]:
    """
    同一主题保留最新状态与独立待办；全局先给未闭环动作分配预算，再保留现状。

    @param entries 同一主题内按发生时间排列的原始事实和正文。
    @param summary 是否只取适用于全局主线的完整概览句。
    @return 各栏目有序的完整片段。
    """
    grouped, context = {}, []
    for row, detail in entries:
        key = _project_section(row)
        if key in grouped and key != "open_items":
            continue
        if not summary:
            grouped.setdefault(key, []).append(detail.replace("\n", "；").rstrip("。；; "))
            continue
        sentences = [s for s in summary_sentences(detail) if not global_summary_noise(s)]
        if not sentences:
            continue
        pending = [s for s in sentences if OPEN_TASK.search(s) and not _task_closed(s)] if key == "open_items" else []
        if pending and (status := next((s for s in sentences if s not in pending), None)):
            context.append(status.rstrip("。！？.!?；; "))
        grouped.setdefault(key, []).extend(s.rstrip("。！？.!?；; ") for s in (pending or sentences[:1]))
    if context:
        grouped["open_items"].extend(context)
    return grouped


def _section_lines(rows, themes) -> list[tuple[str, str]]:
    """
    在项目四栏中输出每主题的最新状态与独立未闭环事项，普通项目保留原有事实顺序。

    @param rows 当前项目的有界事实输入。
    @param themes 同一批事实的最新主题分组，没有主题时为空。
    @return 按优先顺序排列的栏目与完整条目。
    """
    if not themes:
        return [(_project_section(row), row["body"]) for row in sorted(rows, key=_priority)]

    lines = []
    for label, entries in themes:
        if not label:
            lines.extend((_project_section(row), detail) for row, detail in entries)
            continue
        for key, details in _theme_details(entries).items():
            lines.append((key, f"【{label}】" + "；".join(details) + "。"))
    return lines


def clip_section(text: str, limit: int) -> str:
    """
    优先保留完整句子；仅在首句超限时保留带省略号的安全分句，不截断标识符。

    @param text 栏目原文。
    @param limit 包含引号和转义的单栏字节上限。
    @return 满足预算的正文、明确省略的片段或安全占位。
    """
    if conservative_units(canonical_json(text)) <= limit:
        return text

    whole_lines = text.splitlines()
    if any(THEME_LINE.fullmatch(line) for line in whole_lines):
        while whole_lines and conservative_units(canonical_json("\n".join(whole_lines))) > limit:
            whole_lines.pop()
        return "\n".join(whole_lines) or (EMPTY_SECTION if conservative_units(canonical_json(EMPTY_SECTION)) <= limit else "")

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
    按固定栏目合成安全投影，主题行整体取舍，普通事实只在安全句读裁剪。

    @param rows 已限定可见性和用途的事实行。
    @param section_bytes 单栏规范 JSON 的最大字节数。
    @return 四栏正文及是否因预算缩短或省略内容。
    """
    sections, clipped = defaultdict(list), False
    for key, text in _section_lines(rows, _theme_groups(rows)):
        lines = sections[key]
        if conservative_units(canonical_json("\n".join([*lines, text]))) <= section_bytes:
            lines.append(text)
        else:
            clipped = True
            if not lines and not THEME_LINE.match(text):
                lines.append(clip_section(text, section_bytes))

    body = {key: "\n".join(sections[key]) or EMPTY_SECTION for key in PROJECT_SECTIONS}
    if rows and body["position"] == EMPTY_SECTION:
        body["position"] = f"当前有 {len(rows)} 条有效记录。"
    return body, clipped


def _local_project_brief(rows) -> CompactResult:
    """
    按整份 JSON 预算合成四栏，先给每栏首条完整事实，再按优先级追加。

    @param rows 当前项目的有效事实行。
    @return 不含残缺事实的本地简报；有未容纳的条目时标记受限。
    """
    entries = _section_lines(rows, _theme_groups(rows))
    body = dict.fromkeys(PROJECT_SECTIONS, EMPTY_SECTION)
    if rows:
        body["position"] = f"当前有 {len(rows)} 条有效记录。"
    used, filled = set(), set()

    def append_entry(index: int) -> bool:
        """
        仅在追加完整条目后仍符合项目总预算时保留变更。

        @param index 尚未入栏的条目序号。
        @return 是否保留完整条目。
        """
        key, text = entries[index]
        previous = body[key]
        body[key] = previous + "\n" + text if key in filled else text
        if conservative_units(canonical_json(body)) > PROJECT_BRIEF_BYTES:
            body[key] = previous
            return False
        used.add(index)
        filled.add(key)
        return True

    for key in PROJECT_SECTIONS:
        first = next((i for i, (section, _) in enumerate(entries) if section == key), None)
        if first is not None:
            append_entry(first)

    for i in range(len(entries)):
        if i not in used and not append_entry(i):
            break
    return CompactResult(canonical_json(body), limited=len(used) < len(entries))


def _work_summary(project: BriefInput) -> str:
    """
    持续项目只选一至两句可核实概览，混合议题按完整主题行排列。

    @param project 当前可见项目的有效事实及已验证简报。
    @return 无底层堆砌的完整短句或安全占位。
    """
    rows = [row for row in project.facts if not global_summary_noise(row["body"])]
    themes = _theme_groups(rows)
    lines = []
    if themes:
        for label, entries in themes:
            prefix = f"【{label}】" if label else ""
            chosen = []
            for details in _theme_details(entries, summary=True).values():
                for detail in details:
                    text = prefix + "；".join([*chosen, detail]) + "。"
                    proposed = "\n".join([*lines, text])
                    if conservative_units(proposed) <= WORKSTREAM_SUMMARY_BYTES and not global_summary_noise(proposed):
                        chosen.append(detail)
            if chosen:
                lines.append(prefix + "；".join(chosen) + "。")
        return "\n".join(lines) or EMPTY_SECTION

    body = project.body if project.matches_input else None
    body = body or project_projection(rows, section_bytes=WORKSTREAM_SUMMARY_BYTES * 2)[0]
    placeholders = {EMPTY_SECTION, f"当前有 {len(project.facts)} 条有效记录。", f"当前有 {len(rows)} 条有效记录。"}
    sections = []
    for key in ("position", "open_items", "deliverables", "architecture"):
        if body[key] in placeholders:
            continue
        clean = [s for line in body[key].splitlines() if not global_summary_noise(line)
                 for s in summary_sentences(line)
                 if not global_summary_noise(s) and conservative_units(s) <= WORKSTREAM_SUMMARY_BYTES]
        if clean:
            sections.append(clean)
    for sentence in [*(group[0] for group in sections), *(s for group in sections for s in group[1:])]:
        proposed = "\n".join([*lines, sentence])
        if sentence not in lines and not global_summary_noise(proposed) and conservative_units(proposed) <= WORKSTREAM_SUMMARY_BYTES:
            lines.append(sentence)
        if len(lines) == 2:
            break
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
    work = body["workstreams"]
    original_count = len(work)
    while work and (conservative_units(canonical_json(body)) > GLOBAL_BRIEF_BYTES
                    or conservative_units(canonical_json(display_global(body, names))) > GLOBAL_DISPLAY_BYTES):
        work.pop()
    if len(work) == original_count:
        return result
    return replace(result, brief_json=canonical_json(body), limited=True)


def local_brief(item: BriefInput, projects: list[BriefInput]) -> CompactResult:
    """
    从同一作用域的当前真相源生成本地简报，不作推测或自动淘汰。

    @param item 当前项目或全局作用域。
    @param projects 全部当前可见的活跃项目。
    @return 规范、稳定且有界的 SQLite 正文。
    """
    if item.pid != 1:
        return _local_project_brief(item.facts)
    preferences, limited = profile_text(f["body"] for f in profile_rows(item, projects))
    body = {"preferences": preferences, "workstreams": []}
    for project in sorted(projects, key=lambda p: recency_key(p.latest, p.key)):
        body["workstreams"].append({"project": project.key, "summary": _work_summary(project)})
        if conservative_units(canonical_json(body)) > GLOBAL_BRIEF_BYTES:
            body["workstreams"].pop()
            break
    limited = limited or len(body["workstreams"]) < len(projects)
    return fit_global(CompactResult(canonical_json(body), limited=limited), {p.key: p.name for p in projects})


def public_brief(item: BriefInput | None, projects: list[BriefInput], config: Config, *, entries: bool = False,
                 warning: dict | None = None, model_fallbacks: list[dict] | None = None,
                 migration_required: bool = False) -> dict:
    """
    生成只读公开结果，固定保留正式正文、项目完整名称与健康提示。

    @param item 目标作用域；被排除的默认全局正文为 None。
    @param projects 可见活跃项目入口。
    @param config 展示时区。
    @param entries 是否包含默认模式的项目入口。
    @param warning 轻量健康警告，健康时为 None。
    @param model_fallbacks 与当前配置匹配的阶段降级记录，超长标识只在简报中裁剪。
    @param migration_required 是否尚未执行提供简报存储的 v2 迁移。
    @return 计入尾换行仍不超过 40000 字节的结果；项目正文不再裁剪。
    """
    global_scope = item is None or item.pid == 1
    projects = sorted(projects, key=lambda p: recency_key(p.latest, p.key))
    row = item.stored if item and item.body is not None else None
    has_input = item is not None and item.has_input
    body = item.body if row is not None else None
    data = {"scope": "global" if global_scope else "project", "project": item.key if item else "global",
            "project_name": item.name if item else "全局", "state": "ready" if row else "pending" if has_input else "empty",
            "mode": row["mode"] if row else None, "provider": row["provider"] if row else None,
            "generated_at": iso_time(row["generated_at"], config.tz) if row else None,
            "last_compacted_at": iso_time(item.last_compacted_at, config.tz) if item else None,
            "active_facts": len(item.facts) if item else 0, "new_active": len(item.new) if item else 0,
            "limited": bool(row and row["limited"]), "fallback_reason": row["fallback_reason"] if row else None,
            "brief": display_global(body, item.project_names) if global_scope and body is not None else body}
    if global_scope:
        data["active_projects"] = len(projects)
        if (shown := data["brief"]) is not None:
            work = shown["workstreams"]
            while work and conservative_units(canonical_json(shown)) > GLOBAL_DISPLAY_BYTES:
                work.pop()
                data["limited"] = True
    if migration_required:
        data["migration_required"] = True
    if warning:
        data["health_warning"] = warning
    data["model_fallbacks"] = model_fallbacks or []
    if entries:
        listing = []
        for p in projects[:PROJECT_ENTRIES]:
            summary = p.body["position"].splitlines()[0] if p.body else None
            listing.append({"project": p.key, "project_name": p.name, "state": "ready" if p.body else "pending",
                            "active_facts": len(p.facts), "latest_time": iso_time(p.latest, config.tz),
                            "summary": clip_bytes(summary, 237) + "…" if summary and conservative_units(summary) > 240 else summary})
        data.update(projects=listing, truncated=len(projects) > len(listing))
    def over_budget() -> bool:
        """
        测量与 CLI 使用同一编码的结果，包含最终换行。

        @return 完整 JSON 是否超出响应上限。
        """
        return conservative_units(canonical_json(data)) + 1 > BRIEF_RESPONSE_BYTES

    if entries and over_budget():
        for entry in reversed(listing):
            if entry["summary"] is not None:
                entry["summary"] = None
                data["truncated"] = True
            if not over_budget():
                break
        while listing and over_budget():
            listing.pop()
            data["truncated"] = True
    if global_scope and data["brief"] is not None:
        work = data["brief"]["workstreams"]
        while work and over_budget():
            work.pop()
            data["limited"] = True
    if model_fallbacks and over_budget():
        data["model_fallbacks"] = [{**row, "primary_model": clip_bytes(row["primary_model"], 256),
                                    "fallback_model": clip_bytes(row["fallback_model"], 256)} for row in model_fallbacks]
        data["model_fallbacks_truncated"] = True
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
            "global_due": bool(overall and overall.global_trigger(config, now) in {"initial", "daily"}),
            "global_pending": bool(overall and overall.has_input and overall.global_dirty),
            "fallback_reasons": dict(Counter(p.stored["fallback_reason"] for p in ready if p.stored["fallback_reason"]))}
