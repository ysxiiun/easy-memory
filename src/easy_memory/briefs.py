"""
简报当前输入、确定性正文、失效判断及有界只读输出。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, replace

from .config import Config
from .facts import VALID, enabled_projects
from .models import (
    BRIEF_RESPONSE_BYTES, GLOBAL_BRIEF_BYTES, GLOBAL_DISPLAY_BYTES, GLOBAL_PROFILE_BYTES, PROJECT_BRIEF_BYTES,
    PROJECT_ENTRIES, WORKSTREAM_SUMMARY_BYTES, CompactResult, Kind, recency_key,
)
from .preprocess import REDACTED, classify_sensitivity, extract_entities
from .schema import schema_version
from .util import DAY_MS, canonical_json, clip_bytes, conservative_units, digest, iso_time, normalize_text
from .validation import (
    EMPTY_SECTION, PROJECT_SECTIONS, THEME_LINE, THEME_PREFIX, TRANSIENT, evidence_sentences, global_summary_noise,
    preference_statement, statement_key, summary_sentences,
)

MIN_NEW_FACTS = 5
BRIEF_WINDOW_MS = 21 * DAY_MS
BRIEF_POLICY = "dualtrack-v3"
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
    @param now 用于事实有效性和简报窗口的统一 UTC 毫秒。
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

    selected = {pid: _brief_rows(rows, now) for pid, rows in facts.items()}
    ids = canonical_json([f["id"] for group in selected.values() for f in group])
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
        rows = selected.get(pid, ())
        proof = {f["id"]: tuple(evidence[f["id"]]) for f in rows}
        fact_state = [([f[k] for k in ("id", "digest", "kind", "origin", "valid_from", "valid_to", "expires_at",
                                       "occurred_at", "recorded_at", "job_sensitive")],
                       [_evidence_state(e) for e in proof[f["id"]]]) for f in rows]
        result[pid] = BriefInput(project, rows, proof, stored.get(pid), frozenset(proof) - baseline[pid],
                                 digest([2, BRIEF_POLICY, tuple(project), fact_state]))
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
    从原作用域提取长期个人偏好与跨项目规则，显式全局事实优先。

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
                if proof["role"] != "user" or proof["session_project"] != item.pid:
                    continue
                excerpt = proof["excerpt"]
                if kind == Kind.PREFERENCE:
                    claim = preference_statement(text, excerpt)
                else:
                    key = statement_key(text)
                    claim = next((s for s in evidence_sentences(excerpt) if statement_key(s) == key), None)
                if claim and not PROFILE_LOCAL.search(claim) and not TRANSIENT.search(claim):
                    rows.append(row)
                    break

    unique = {}
    for row in sorted(rows, key=lambda f: (f["project_id"] != 1, -f["occurred_at"], f["id"])):
        unique.setdefault((row["kind"], normalize_text(row["body"])), row)
    return list(unique.values())


def profile_text(texts) -> tuple[str, bool]:
    """
    以本地第一栏预算选取完整长期事实，不截断偏好和规则正文。

    @param texts 已按画像优先级排列的正文。
    @return 第一栏纯文本及是否因预算省略事实。
    """
    lines = []
    for text in texts:
        if conservative_units(canonical_json("\n".join([*lines, text]))) > GLOBAL_PROFILE_BYTES:
            return "\n".join(lines) or EMPTY_SECTION, True
        lines.append(text)
    return "\n".join(lines) or EMPTY_SECTION, False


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

    body = project.body or project_projection(rows, section_bytes=WORKSTREAM_SUMMARY_BYTES * 2)[0]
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
    @return 计入尾换行仍不超过 32000B 的结果。
    """
    global_scope = item is None or item.pid == 1
    projects = sorted(projects, key=lambda p: recency_key(p.latest, p.key))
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
