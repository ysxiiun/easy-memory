"""
模型候选的严格 JSON、证据和正文校验。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
import math
import re
from collections import Counter
from typing import Never

from .errors import EmemError
from .models import (
    GLOBAL_PROFILE_BYTES, WORKSTREAM_SUMMARY_BYTES,
    CandidateFact, CompactPacket, CompactResult, Evidence, EvidencePacket, Kind, Retirement, Usage, recency_key,
)
from .preprocess import REDACTED, classify_sensitivity, sanitize_text
from .util import canonical_json, conservative_units, normalize_text

PROJECT_SECTIONS = ("position", "architecture", "deliverables", "open_items")
EMPTY_SECTION = "暂无可核实记录。"
DOCUMENT_FAILURES = ("json_invalid", "schema_invalid", "sensitive_output")
FILTER_REASONS = frozenset((*DOCUMENT_FAILURES, "invalid_item", "invalid_evidence", "invalid_retirement",
                            "invalid_workstream", "truncated"))
MARKUP_BLOCK = re.compile(r"(?m)^[^\S\n]*(?:`{3,}[^`\n]*|~{3,}[^~\n]*|(?:={2,}|-{2,}|\*{3,}|_{3,})[^\S\n]*)$")
MARKUP_LINK = re.compile(r"!?\[([^\[\]\n]*)\]\(((?:[^\s()]|\([^\s()]*\))+)\)")
MARKUP_PREFIX = re.compile(r"(?m)^[^\S\n]*(?:#{1,6}(?:[^\S\n]+|$)|(?:[-+*]|\d+[.)])[^\S\n]+)")
COMPACT_BREAK = re.compile(r"[。！？]+|[.!?]+(?=\s|$)|\n")
THEME_LINE = re.compile(r"^【(?P<label>[^】\n]+)】\s*(?P<detail>\S.*)$")
THEME_PREFIX = re.compile(r"^(?P<label>[\w \-·]{2,18})\s*[:：]\s*(?P<detail>\S.*)$")
COMMIT_HASH = re.compile(r"(?<![A-Za-z0-9])[0-9a-f]{40}(?![A-Za-z0-9])", re.I)
DELIVERY_NUMBER = re.compile(r"(?<![\w-])(?:CR|PR|MR|DEPLOY|RELEASE|CHG|CHANGE)[-#:]?\d{2,}(?![\w-])", re.I | re.ASCII)
DELIVERY_LIST = re.compile(
    r"(?:发布|变更|上线)(?:(?:单(?:号)?|编号)\s*】?\s*(?:为|是)?\s*[:：#]?\s*\d{3,}(?:\s*[,，、;/；]\s*|[^\S\r\n]+)"
    r"|\s*】?\s*[:：#]?\s*\d{3,}\s*[,，、;/；]\s*)\d{3,}(?!\d|\.\d)"
)
LOG_LINE = re.compile(
    r"(?mi)^\s*(?:(?:\[?\d{4}-\d{2}-\d{2}[T ][\d:.+Z-]+\]?\s*|\[)?(?:DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL|TRACE)\b"
    r"|at\s+\S+\(.*\)|File\s+[\"'].+[\"'],\s+line\s+\d+|Traceback\b|Caused by:|[\w.]+(?:Error|Exception):)"
)

MAX_FACT_BYTES = 1200
EVIDENCE_CLAUSE = re.compile(
    r"""(?:`[^`。！？!?\n]*`|"[^"。！？!?\n]*"|“[^”。！？!?\n]*”|「[^」。！？!?\n]*」"""
    r"""|(?<![A-Za-z0-9])'[^'。！？!?\n]*'(?![A-Za-z0-9])|[^。！？!?；;\n])+[。！？!?]?"""
)
WRAPPER = re.compile(r"\A```(?:json)?[^\S\n]*\n(.*?)\n```\Z", re.DOTALL | re.IGNORECASE)
QUESTION = re.compile(
    r"(?:为什么|为何|怎么会|请问|(?:想|希望)(?:知道|了解|问)\s*是否"
    r"|能否|可否|能不能|可以吗|好吗|[吗呢么][。.!！]?$|是不是|要不要|不确定|^(?:how|should|can)\b)", re.I,
)
PENDING = r"(?:尚未|暂未|暂不|仍未|并未|还未|还没(?:有)?|没有|未|没|不)"
# 短修饰语不跨分句或并列动作；没有作出类动词时不跨名词定语。
UNDECIDED = re.compile(
    rf"{PENDING}\s*(?:(?:最终|任何|[做作]出?)\s*){{0,3}}(?:决定|确认采用|确定(?!的)|定为|拍板)"
    rf"|{PENDING}\s*(?:[做作]出?\s*[^\s,，。、.!！?？;；:：并且但而]{{1,8}}"
    r"|[^\s,，。、.!！?？;；:：并且但而的]{1,8}的?)\s*决定"
    rf"|决定[^,，;；:：]{{0,6}}{PENDING}\s*(?:[做作]出|确定(?!的)|拍板)"
    rf"|(?:{PENDING}\s*定(?:下来)?|待定)(?=[\s。.!！?？,，;；]|$)"
)
TEMP_SCOPE = r"(?:今天|今日|当天|(?:当前|本(?:次|轮)?|这(?:个|一轮|轮))(?:会话|对话)|本轮|这一轮|这轮)"
TEMP_LIMIT = (
    rf"(?:(?:(?:仅|只)(?:限(?:在|于)?|在|对|适用(?:于)?)?|限(?:在|于)?)\s*{TEMP_SCOPE}(?:\s*(?:有效|生效|适用))?"
    rf"|{TEMP_SCOPE}\s*有效)(?!\w)"
    r"|\bonly (?:for |in |during )?(?:today|(?:the current|this) (?:session|conversation))\b"
)
TRANSIENT = re.compile(
    r"这次|这回|此次|本次|暂时|临时|假如|假设|如果|可能|试试看|转述|(?:朋友|同事|他|她|别人)(?:说|提到)"
    r"|\b(?:this time|for now|temporarily|maybe|hypothetically|if|might)\b|" + TEMP_LIMIT, re.I,
)
TEMP_SENTENCE = re.compile(rf"^[（(]?\s*(?:(?:这个|这条|该)(?:偏好|要求|设置)?\s*)?(?:{TEMP_LIMIT})", re.I)
PREFERENCE_SELF = re.compile(
    r"^(?:我(?:更|一直|长期)?(?:从不|并不|不)?(?:偏好|喜欢|习惯)"
    r"|我(?:长期|一直|通常|经常|平时|主要|日常)(?:都|会)?(?:使用|用|习惯|住在|居住于)"
    r"|我(?:常住(?:在)?|住在|居住在)|我的(?:主力|常用|主要|默认)(?:设备|电脑|手机|系统|环境|工具|语言)\s*(?:是|为|用)"
    r"|偏好|(?:i (?:prefer|(?:do not|don't) (?:prefer|like)|(?:(?:usually|always|regularly) )?use|live in)|prefer|my preference(?: is)?)\b)"
    r"\s*[:：]?\s*(?P<detail>.+)", re.I,
)


def _evidence_clauses(text: str):
    """
    拆分独立声明，保留成对引用中的分号及原始相邻关系。

    @param text 清洁后的消息或事实正文。
    @return 不含声明分号分隔符的非空分句。
    """
    for match in EVIDENCE_CLAUSE.finditer(text):
        if sentence := match[0].strip():
            yield sentence


def _confirmable_evidence(sentence: str) -> bool:
    """
    判断有界分句本身是否能直接作为事实证据。

    @param sentence 清洁的非空分句。
    @return 排除疑问、未决定表述和脱敏片段后的确认结果。
    """
    return (REDACTED not in sentence and not sentence.endswith(("?", "？"))
            and not QUESTION.search(sentence) and not UNDECIDED.search(sentence)
            and conservative_units(sentence) <= MAX_FACT_BYTES)


def evidence_sentences(text: str):
    """
    逐句读取可直接确认的有界证据，忽略仅限定其他陈述的分句。

    @param text 清洁后的消息或事实正文。
    @return 按原顺序产生完整声明。
    """
    return (s for s in _evidence_clauses(text) if _confirmable_evidence(s) and not TEMP_SENTENCE.match(s))


def statement_key(text: str) -> str:
    """
    规范化一条可核对陈述，只忽略书写差异，不抹掉肯否、限定或内部句读。

    @param text 清洁的完整陈述。
    @return 用于等价比对的文本键。
    """
    return normalize_text(text).rstrip("。.!; ")


def preference_statements(excerpt: str):
    """
    从原文定位临时限定；句首限定下一句，其余独立限定只约束紧邻的上一句。

    @param excerpt 清洁的真人消息摘录。
    @return 保留原文顺序的稳定偏好；不同声明的范围不互相传播。
    """
    sentences = tuple(_evidence_clauses(excerpt))
    temporary = {1 if i == 0 else i - 1 for i, sentence in enumerate(sentences) if TEMP_SENTENCE.match(sentence)}
    for i, sentence in enumerate(sentences):
        if (i not in temporary and "是否" not in sentence and not TRANSIENT.search(sentence)
                and PREFERENCE_SELF.fullmatch(statement_key(sentence)) and _confirmable_evidence(sentence)):
            yield sentence


def preference_statement(text: str, excerpt: str) -> str | None:
    """
    找到完整支持候选的自述分句；保留谓语、肯否极性和所有限定。

    @param text 偏好候选的清洁正文。
    @param excerpt 一条真人直接证据的清洁摘录。
    @return 匹配的原始分句，不支持时为 None。
    """
    key = statement_key(text)
    if key.startswith("我偏好"):
        key = key[1:]
    for sentence in preference_statements(excerpt):
        normalized = statement_key(sentence)
        if normalized.startswith("我偏好"):
            normalized = normalized[1:]
        if key == normalized:
            return sentence
    return None


def preference_supported(text: str, excerpt: str) -> bool:
    """
    判断候选是否由一条完整、稳定且极性一致的真人自述支持。

    @param text 偏好候选的清洁正文。
    @param excerpt 一条真人直接证据的清洁摘录。
    @return 是否存在可直接核对的相关稳定自述。
    """
    return preference_statement(text, excerpt) is not None


def _pairs(items):
    """
    在构造对象前拒绝重复键，避免最后一个值静默覆盖约束。

    @param items 解析出的有序键值对。
    @return 无重复键的字典。
    @throws ValueError 包含重复键。
    """
    result = dict(items)
    if len(items) != len(result):
        raise ValueError
    return result


def _reject_constant(value):
    """
    拒绝非标准 JSON 的 NaN 和 Infinity 扩展。

    @param value 解析器读到的扩展值。
    @return 无，此函数总是抛错。
    @throws ValueError 不是合法的 JSON 常量。
    """
    raise ValueError


def _finite(value: str) -> float:
    """
    拒绝有限 JSON 字面量在 Python 解码后溢出成无穷。

    @param value JSON 浮点数字面量。
    @return 有限浮点值。
    @throws ValueError 数值无法有限表示。
    """
    result = float(value)
    if not math.isfinite(result):
        raise ValueError
    return result


def load_strict_json(text: str, *, fenced: bool = False):
    """
    解析完整文档；可选允许一个完整 JSON 围栏，不扫描猜测子串。

    @param text 完整响应。
    @param fenced 是否允许一个单独围栏。
    @return 解析后的 JSON 值。
    @throws EmemError 无效 JSON、重复键或非有限常量。
    """
    text = text.strip()
    match = WRAPPER.fullmatch(text) if fenced else None
    try:
        return json.loads(match[1] if match else text, object_pairs_hook=_pairs,
                          parse_constant=_reject_constant, parse_float=_finite)
    except (ValueError, RecursionError):
        raise EmemError("E_CANDIDATE_INVALID", reason="json_invalid") from None


def _reject_candidate(reason: str, filtered: Counter[str]) -> Never:
    """
    记录一次不能采用整份候选的固定原因，不携带模型原文。

    @param reason 代码定义的整份候选失败原因。
    @param filtered 当前任务或作用域的过滤计数。
    @return 无，此函数总是抛错。
    @throws EmemError 携带固定子原因的候选失败。
    """
    filtered[reason] += 1
    raise EmemError("E_CANDIDATE_INVALID", reason=reason)


def _candidate_document(payload, filtered: Counter[str]) -> dict:
    """
    两阶段共用的候选对象解析；只接受完整 JSON 文档或单层围栏。

    @param payload 适配器提供的 JSON 值或候选原文。
    @param filtered 当前任务或作用域的过滤计数。
    @return 已解码的根对象。
    @throws EmemError JSON 非法或根节点不是对象。
    """
    if type(payload) is str:
        try:
            payload = load_strict_json(payload, fenced=True)
        except EmemError:
            _reject_candidate("json_invalid", filtered)
    if type(payload) is not dict:
        _reject_candidate("schema_invalid", filtered)
    return payload


def filtered_error_code(reason: str | None, filtered: Counter[str]) -> str | None:
    """
    为账本生成固定原因摘要，不把条目过滤提升成任务级错误。

    @param reason 已按快照与真实故障优先级确定的任务级原因。
    @param filtered 当前任务或作用域的过滤计数。
    @return 账本错误码，完整成功时为 None。
    """
    if reason == "E_CANDIDATE_INVALID":
        cause = next((key for key in DOCUMENT_FAILURES if filtered[key]), None)
        return f"{reason}:{cause}" if cause else reason
    if reason:
        return reason
    entries = [f"{key}={filtered[key]}" for key in sorted(FILTER_REASONS) if filtered[key]]
    return "FILTERED:" + ",".join(entries) if entries else None


def resolve_evidence(ids, packet: EvidencePacket) -> tuple[Evidence, ...]:
    """
    仅解析本轮实际发送的证据编号，拒绝空、重复和伪造引用。

    @param ids 模型返回的编号数组。
    @param packet 当前核心生成的证据包。
    @return 按引用顺序映射的证据。
    @throws EmemError 编号非法或不属于此包。
    """
    by_id = {e.id: e for e in packet.evidence}
    if (type(ids) is not list or not 1 <= len(ids) <= 12
            or any(type(key) is not str or key not in by_id for key in ids) or len(set(ids)) != len(ids)):
        raise EmemError("E_CANDIDATE_INVALID")
    return tuple(by_id[key] for key in ids)


def validate_candidates(payload, packet: EvidencePacket, *, external: bool = True,
                        filtered_reasons: Counter[str] | None = None) -> tuple[CandidateFact, ...]:
    """
    独立验证每条候选；只有整份 JSON 或根结构错误才拒绝整个任务的模型结果。

    @param payload JSON 对象或严格 JSON 文本。
    @param packet 实际用于生成候选的证据包。
    @param external 外部偏好可转述，但只绑定实发的非敏感真人引用；本地保留直接自述识别。
    @param filtered_reasons 可选的固定原因计数，按每条首要问题累加。
    @return 按原顺序保留上限内的合格候选，允许为空。
    @throws EmemError JSON 或根结构不符合协议。
    """
    filtered = Counter() if filtered_reasons is None else filtered_reasons
    body = _candidate_document(payload, filtered)
    facts = body.get("facts")
    if type(facts) is not list:
        _reject_candidate("schema_invalid", filtered)

    ranked = []
    for fact in facts:
        if (type(fact) is not dict or type(fact.get("kind")) is not str
                or fact["kind"] not in Kind._value2member_map_ or type(fact.get("text")) is not str):
            filtered["invalid_item"] += 1
            continue

        kind = Kind(fact["kind"])
        try:
            evidence = resolve_evidence(fact.get("evidence_ids"), packet)
        except EmemError:
            filtered["invalid_evidence"] += 1
            continue

        if kind == Kind.PREFERENCE:
            evidence = tuple(e for e in evidence if e.role == "user" and (not external or not classify_sensitivity(e.text)))
        if kind in {Kind.DECISION, Kind.RULE, Kind.PREFERENCE} and not any(e.role == "user" for e in evidence):
            filtered["invalid_evidence"] += 1
            continue

        approved = sanitize_text(fact["text"])
        if approved.sensitive:
            filtered["sensitive_output"] += 1
            continue
        try:
            size = conservative_units(approved.text)
        except UnicodeEncodeError:
            size = 0
        if not 0 < size <= MAX_FACT_BYTES:
            filtered["invalid_item"] += 1
            continue

        if not external and kind == Kind.PREFERENCE:
            evidence = tuple(e for e in evidence if preference_supported(approved.text, e.text))
            if not evidence:
                filtered["invalid_evidence"] += 1
                continue

        if len(ranked) >= packet.max_candidates:
            filtered["invalid_item"] += 1
            continue
        ranked.append(CandidateFact(kind, approved.text, evidence))
    return tuple(ranked)


def local_path(path: str) -> bool:
    """
    判断已提取引用是否暴露机器上的绝对位置或私有 Home。

    @param path 已规范路径分隔符的引用。
    @return 是否依赖本机绝对位置。
    """
    return path.startswith(("/", "~/")) or bool(re.match(r"^[A-Za-z]:/", path))


def _compact_text(value, filtered: Counter[str]) -> str | None:
    """
    先检查原文敏感信号，再剥离 Markdown 标记并清洗保留下来的正文。

    @param value 未信任的简报正文、主线或淘汰理由。
    @param filtered 当前作用域的固定原因计数。
    @return 清洁文本，非法类型或编码返回 None；空白返回空串。
    @throws EmemError 原文或改写后的文本命中硬敏感条件。
    """
    if type(value) is not str:
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None

    raw = sanitize_text(value)
    if raw.sensitive:
        _reject_candidate("sensitive_output", filtered)

    plain = value.replace("\r\n", "\n").replace("\r", "\n")
    revised = MARKUP_PREFIX.sub("", MARKUP_BLOCK.sub("", plain))
    revised = MARKUP_LINK.sub(lambda match: f"{match[1]} ({match[2]})", revised)
    if revised == plain:
        return raw.text

    clean = sanitize_text(revised)
    if clean.sensitive:
        _reject_candidate("sensitive_output", filtered)
    return clean.text


def _clip_compact_text(text: str, limit: int, *, json_string: bool = False) -> str:
    """
    保留预算内最后一个完整句子或完整行，无安全句读时按字符裁剪并加省略号。

    @param text 已完成隐私检查的正文。
    @param limit 字段的实际字节预算。
    @param json_string 是否计入 JSON 引号与转义，而非只测量正文。
    @return 未改变或有界的纯文本。
    """
    measure = (lambda value: conservative_units(canonical_json(value))) if json_string else conservative_units
    if measure(text) <= limit:
        return text

    left, right = 0, len(text)
    while left < right:
        mid = (left + right + 1) // 2
        if measure(text[:mid]) <= limit:
            left = mid
        else:
            right = mid - 1

    complete = 0
    for match in COMPACT_BREAK.finditer(text):
        end = match.start() if match[0] == "\n" else match.end()
        if end > left:
            break
        complete = end
    if complete:
        return text[:complete].rstrip()

    while left and measure(text[:left].rstrip() + "…") > limit:
        left -= 1
    return text[:left].rstrip() + "…" if left else ""


def profile_text(texts) -> tuple[str, bool]:
    """
    用完整事实组成第一栏；本地生成与外部空栏补齐采用同一预算。

    @param texts 按画像优先级排列的事实正文，外部补齐只能使用实发画像。
    @return 第一栏文本及是否因预算省略事实。
    """
    lines = []
    for text in texts:
        if conservative_units(canonical_json("\n".join([*lines, text]))) > GLOBAL_PROFILE_BYTES:
            return "\n".join(lines) or EMPTY_SECTION, True
        lines.append(text)
    return "\n".join(lines) or EMPTY_SECTION, False


def summary_sentences(text: str) -> list[str]:
    """
    沿显式句读拆开概览，不拆分版本号、代码实体或 URL 中无空格的标点。

    @param text 完整简报栏目或模型主线正文。
    @return 保留结束标点的完整句子。
    """
    return [match[0].strip() for line in text.splitlines()
            for match in re.finditer(r".+?(?:[。！？]+|[.!?]+(?=\s|$)|$)", line.strip())]


def global_summary_noise(text: str) -> bool:
    """
    识别全局主线不应包含的确定性底层标记，不限制项目正文或原子事实。

    @param text 待验证的全局项目概览或完整备选句。
    @return 是否含完整提交 hash、发布编号清单或可识别日志行。
    """
    if COMMIT_HASH.search(text) or DELIVERY_LIST.search(text) or len(DELIVERY_NUMBER.findall(text)) > 1 or LOG_LINE.search(text):
        return True
    for line in text.splitlines():
        line = line.strip()
        theme = THEME_LINE.fullmatch(line) or THEME_PREFIX.fullmatch(line)
        if theme and LOG_LINE.match(theme["detail"]):
            return True
    return False


def _compact_project(body: dict, limit: int, filtered: Counter[str]) -> tuple[dict, bool]:
    """
    规范四栏并按实际 JSON 字节共享预算；先完整保留能放下的短栏目。

    @param body 模型提供的项目简报根对象。
    @param limit 规范正文的字节上限。
    @param filtered 当前作用域的固定原因计数。
    @return 四栏正文及是否发生容量裁剪。
    @throws EmemError 缺少合法栏目、全部无正文或存在硬敏感信号。
    """
    sections = {key: _compact_text(body.get(key), filtered) for key in PROJECT_SECTIONS}
    if None in sections.values() or not any(text and text != EMPTY_SECTION for text in sections.values()):
        _reject_candidate("schema_invalid", filtered)

    brief = {key: text or EMPTY_SECTION for key, text in sections.items()}
    if conservative_units(canonical_json(brief)) <= limit:
        return brief, False

    remaining = limit - conservative_units(canonical_json(dict.fromkeys(PROJECT_SECTIONS, "")))
    sizes = {key: conservative_units(canonical_json(text)) - 2 for key, text in brief.items()}
    for count, key in enumerate(sorted(brief, key=sizes.__getitem__)):
        share = remaining // (len(brief) - count)
        if sizes[key] > share:
            brief[key] = _clip_compact_text(brief[key], share + 2, json_string=True)
        remaining -= conservative_units(canonical_json(brief[key])) - 2
    return brief, True


def _compact_global(body: dict, packet: CompactPacket, filtered: Counter[str]) -> tuple[dict, bool, bool]:
    """
    规范全局画像和实发项目主线，兼容画像字符串数组与按匿名键组织的主线字典。
    主线先选首条有效项，再按近期排序和裁剪。

    @param body 模型提供的全局简报根对象。
    @param packet 当前调用实际发送的匿名项目及画像。
    @param filtered 当前作用域的固定原因计数。
    @return 规范正文、是否缺少项目覆盖、是否发生容量裁剪。
    @throws EmemError 整份结构或正文无效，或文本命中硬敏感条件。
    """
    entries, preferences = body.get("workstreams"), body.get("preferences")
    if type(preferences) is list and all(type(line) is str for line in preferences):
        preferences = "\n".join(preferences)
    preferences = _compact_text(preferences, filtered)
    if type(entries) not in (list, dict) or preferences is None:
        _reject_candidate("schema_invalid", filtered)

    if type(entries) is dict:
        rows = ((key, value.get("summary") if type(value) is dict else value) for key, value in entries.items())
    else:
        rows = ((row.get("project"), row.get("summary")) if type(row) is dict else (None, None)
                for row in entries)

    ordered = [p.key for p in sorted(packet.projects, key=lambda p: recency_key(p.latest_at, p.key))]
    projects, by_key = set(ordered), {}
    for key, value in rows:
        summary = _compact_text(value, filtered)
        if type(key) is not str or key not in projects or key in by_key or not summary or summary == EMPTY_SECTION:
            filtered["invalid_workstream"] += 1
            continue
        by_key[key] = summary

    has_profile = bool(packet.facts and preferences and preferences != EMPTY_SECTION)
    if not by_key and not has_profile:
        _reject_candidate("schema_invalid", filtered)

    clipped = False
    if not packet.facts:
        preferences = EMPTY_SECTION
    elif not has_profile:
        preferences, clipped = profile_text(f.text for f in packet.facts)
    else:
        fitted = _clip_compact_text(preferences, GLOBAL_PROFILE_BYTES, json_string=True)
        clipped = fitted != preferences
        preferences = fitted

    work = []
    for key in ordered:
        if key in by_key:
            summary = _clip_compact_text(by_key[key], WORKSTREAM_SUMMARY_BYTES)
            clipped |= summary != by_key[key]
            work.append({"project": key, "summary": summary})
    brief = {"preferences": preferences, "workstreams": work}
    limit = packet.max_brief_bytes
    while conservative_units(canonical_json(brief)) > limit:
        work.pop()
        clipped = True
    return brief, len(work) < len(ordered), clipped


def _compact_retirements(entries: list, packet: CompactPacket, filtered: Counter[str]) -> tuple[Retirement, ...]:
    """
    依实发事实别名按序接受合法淘汰；同一旧事实只能出现一次，且关系不能成链。

    @param entries 模型提供的淘汰数组，允许为空。
    @param packet 实发事实和该作用域的淘汰额度。
    @param filtered 当前作用域的固定原因计数。
    @return 按接收顺序映射至本地事实 ID 的关系。
    @throws EmemError 任一已提供的淘汰理由命中硬敏感条件。
    """
    aliases = {fact.alias: fact for fact in packet.facts}
    olds, targets, relations = set(), set(), []
    maximum = packet.max_retirements
    for row in entries:
        if type(row) is not dict:
            filtered["invalid_retirement"] += 1
            continue
        reason_ok = "reason" not in row or _compact_text(row["reason"], filtered) is not None
        a, b = row.get("old_id"), row.get("replaced_by")
        if (not reason_ok or type(a) is not str or type(b) is not str or a not in aliases or b not in aliases
                or a in olds or a in targets or b in olds or len(relations) >= maximum):
            filtered["invalid_retirement"] += 1
            continue
        old, new = aliases[a], aliases[b]
        if old.project_id != new.project_id or old.kind != new.kind or old.origin == "manual" or old.order >= new.order:
            filtered["invalid_retirement"] += 1
            continue
        olds.add(a)
        targets.add(b)
        relations.append(Retirement(old.id, new.id))
    return tuple(relations)


def validate_compact_result(payload, packet: CompactPacket, *, filtered_reasons: Counter[str] | None = None) -> CompactResult:
    """
    保留有效简报，逐条过滤淘汰与主线；仅根协议错误或硬敏感文本拒绝整份结果。

    @param payload 未信任的模型 JSON 值或单文档文本。
    @param packet 本轮实际发送的完整事实与匿名项目输入。
    @param filtered_reasons 可选的固定原因计数；同一结果的多处裁剪只计一次。
    @return 规范简报正文及用本地 ID 表示的淘汰关系。
    @throws EmemError 文档、必要栏目或硬敏感检查失败。
    """
    filtered = Counter() if filtered_reasons is None else filtered_reasons
    document = _candidate_document(payload, filtered)
    entries, body = document.get("retirements"), document.get("brief")
    if type(entries) is not list or type(body) is not dict:
        _reject_candidate("schema_invalid", filtered)

    omitted = False
    if packet.scope == "project":
        brief, clipped = _compact_project(body, packet.max_brief_bytes, filtered)
    else:
        brief, omitted, clipped = _compact_global(body, packet, filtered)
    relations = _compact_retirements(entries, packet, filtered)
    if clipped:
        filtered["truncated"] += 1
    encoded = canonical_json(brief)
    assert conservative_units(encoded) <= packet.max_brief_bytes
    return CompactResult(encoded, relations, omitted or clipped)


def validate_usage(raw, in_key: str, out_key: str) -> Usage | None:
    """
    将已确认的非负整数 token 统计映射到账本；非法或缺失保守记未知。

    @param raw 供应商用量段。
    @param in_key 输入 token 字段名。
    @param out_key 输出 token 字段名。
    @return 核心用量或 None，布尔值不视为整数。
    """
    if not isinstance(raw, dict):
        return None
    input_tokens, output_tokens = raw.get(in_key), raw.get(out_key)
    if all(type(n) is int and 0 <= n <= 1_000_000_000_000 for n in (input_tokens, output_tokens)):
        return Usage(input_tokens, output_tokens)
    return None
