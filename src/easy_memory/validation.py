"""
模型候选的严格 JSON、证据和正文校验。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
import math
import re

from .errors import EmemError
from .models import (
    WORKSTREAM_SUMMARY_BYTES, CandidateFact, CompactPacket, CompactResult, Evidence, EvidencePacket, Kind, Retirement,
    Usage, recency_key,
)
from .preprocess import REDACTED, classify_sensitivity, extract_compact_paths, extract_paths, sanitize_text
from .util import canonical_json, conservative_units, normalize_text

PROJECT_SECTIONS = ("position", "architecture", "deliverables", "open_items")
EMPTY_SECTION = "暂无可核实记录。"
MARKUP_BLOCK = re.compile(r"(?m)^\s*(?:#{1,6}(?:\s|$)|`{3,}|~{3,}|(?:={2,}|-{2,})\s*$)")
MARKUP_LINK = re.compile(r"\[[^\[]*\]\(")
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

MAX_FACT_BYTES = 800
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
        raise EmemError("E_CANDIDATE_INVALID") from None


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


def validate_candidates(payload, packet: EvidencePacket, *, external: bool = True) -> tuple[CandidateFact, ...]:
    """
    原子校验整批候选，任何正文、字段或引用不合法都不接受部分结果。

    @param payload JSON 对象或严格 JSON 文本。
    @param packet 实际用于生成候选的证据包。
    @param external 是否需要拒绝外部模型伪造的引用及路径。
    @return 已绑定证据的候选元组，允许为空。
    @throws EmemError 根结构、正文或证据不符合协议。
    """
    if isinstance(payload, str):
        payload = load_strict_json(payload, fenced=True)
    if (type(payload) is not dict or set(payload) != {"facts"} or type(payload["facts"]) is not list
            or len(payload["facts"]) > packet.max_candidates):
        raise EmemError("E_CANDIDATE_INVALID")
    ranked = []
    for fact in payload["facts"]:
        if type(fact) is not dict or set(fact) != {"kind", "text", "evidence_ids"}:
            raise EmemError("E_CANDIDATE_INVALID")
        if type(fact["kind"]) is not str or fact["kind"] not in Kind._value2member_map_ or type(fact["text"]) is not str:
            raise EmemError("E_CANDIDATE_INVALID")
        kind = Kind(fact["kind"])
        evidence = resolve_evidence(fact["evidence_ids"], packet)
        if kind in {Kind.DECISION, Kind.RULE} and not any(e.role == "user" for e in evidence):
            raise EmemError("E_CANDIDATE_INVALID")
        text = fact["text"]
        approved = sanitize_text(text)
        if not approved.text or approved.sensitive or conservative_units(approved.text) > MAX_FACT_BYTES:
            raise EmemError("E_CANDIDATE_INVALID")
        if kind == Kind.PREFERENCE:
            evidence = tuple(e for e in evidence if e.role == "user" and preference_supported(approved.text, e.text))
            if not evidence:
                raise EmemError("E_CANDIDATE_INVALID")
        if external:
            # 同时校验原文，避免被替换成占位符的绝对路径绕过校验。
            paths = extract_paths(text)
            if approved.text != text:
                paths.update(extract_paths(approved.text))
            if paths and not paths <= set().union(*(extract_paths(e.text) for e in evidence)):
                raise EmemError("E_CANDIDATE_INVALID")
        ranked.append(CandidateFact(kind, approved.text, evidence))
    return tuple(ranked)


def local_path(path: str) -> bool:
    """
    判断已提取引用是否暴露机器上的绝对位置或私有 Home。

    @param path 已规范路径分隔符的引用。
    @return 是否依赖本机绝对位置。
    """
    return path.startswith(("/", "~/")) or bool(re.match(r"^[A-Za-z]:/", path))


def _compact_text(value, allowed_paths: set[str], max_bytes: int) -> str:
    """
    校验模型提供的纯文本，拒绝清洗会掩盖的绝对路径或敏感信号。

    @param value 未信任的候选字段。
    @param allowed_paths 本轮实际发送材料中的路径。
    @param max_bytes 字段的 UTF-8 字节上限。
    @return 供持久化的清洁纯文本。
    @throws EmemError 非法编码、标题、内容或路径。
    """
    if type(value) is not str or not value.strip():
        raise EmemError("E_CANDIDATE_INVALID")
    try:
        if conservative_units(value) > max_bytes or MARKUP_BLOCK.search(value) or MARKUP_LINK.search(value):
            raise EmemError("E_CANDIDATE_INVALID")
        clean = sanitize_text(value)
        paths = extract_compact_paths(value) | extract_compact_paths(clean.text)
        valid = (0 < conservative_units(clean.text) <= max_bytes and not clean.sensitive
                 and not classify_sensitivity(value) and not MARKUP_BLOCK.search(clean.text)
                 and not MARKUP_LINK.search(clean.text) and paths <= allowed_paths and not any(map(local_path, paths)))
    except UnicodeError:
        valid = False
    if not valid:
        raise EmemError("E_CANDIDATE_INVALID")
    return clean.text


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


def validate_compact_result(payload, packet: CompactPacket) -> CompactResult:
    """
    校验整批 Stage 2 候选，拒绝包外引用、冲突关系和不合格简报。

    @param payload 未信任的模型 JSON 对象或单文档文本。
    @param packet 本轮真正发送的完整事实和匿名项目输入。
    @return 规范简报正文及用本地 ID 表示的淘汰关系。
    @throws EmemError 任一字段或关系非法，整批拒绝。
    """
    if type(payload) is str:
        payload = load_strict_json(payload)
    if type(payload) is not dict or set(payload) != {"retirements", "brief"}:
        raise EmemError("E_CANDIDATE_INVALID")
    entries, body = payload["retirements"], payload["brief"]
    if type(entries) is not list or len(entries) > packet.max_retirements or type(body) is not dict:
        raise EmemError("E_CANDIDATE_INVALID")
    allowed_paths = set().union(*(extract_compact_paths(f.text) for f in packet.facts),
                                *(extract_compact_paths(text) for p in packet.projects for _, text in p.sections))
    aliases = {f.alias: f for f in packet.facts}
    olds, targets, relations = set(), set(), []
    for row in entries:
        if type(row) is not dict or set(row) - {"old_id", "replaced_by", "reason"} or not {"old_id", "replaced_by"} <= row.keys():
            raise EmemError("E_CANDIDATE_INVALID")
        a, b = row["old_id"], row["replaced_by"]
        if type(a) is not str or type(b) is not str or a not in aliases or b not in aliases or a in olds:
            raise EmemError("E_CANDIDATE_INVALID")
        old, new = aliases[a], aliases[b]
        if old.project_id != new.project_id or old.kind != new.kind or old.origin == "manual" or old.order >= new.order:
            raise EmemError("E_CANDIDATE_INVALID")
        if "reason" in row:
            _compact_text(row["reason"], allowed_paths, 160)
        olds.add(a)
        targets.add(b)
        relations.append(Retirement(old.id, new.id))
    if olds & targets:
        raise EmemError("E_CANDIDATE_INVALID")

    limit = packet.max_brief_bytes
    omitted = False
    if packet.scope == "project":
        if set(body) != set(PROJECT_SECTIONS):
            raise EmemError("E_CANDIDATE_INVALID")
        brief = {key: _compact_text(body[key], allowed_paths, limit) for key in PROJECT_SECTIONS}
    else:
        if set(body) != {"preferences", "workstreams"} or type(body["workstreams"]) is not list:
            raise EmemError("E_CANDIDATE_INVALID")
        ordered = [p.key for p in sorted(packet.projects, key=lambda p: recency_key(p.latest_at, p.key))]
        projects, by_key = set(ordered), {}
        for row in body["workstreams"]:
            if (type(row) is not dict or set(row) != {"project", "summary"} or type(row["project"]) is not str
                    or row["project"] not in projects or row["project"] in by_key):
                raise EmemError("E_CANDIDATE_INVALID")
            summary = _compact_text(row["summary"], allowed_paths, WORKSTREAM_SUMMARY_BYTES)
            theme_lines = [THEME_LINE.fullmatch(line) for line in summary.splitlines()]
            if (global_summary_noise(row["summary"]) or global_summary_noise(summary)
                    or (len(summary_sentences(summary)) > 2 and not all(theme_lines))
                    or any(match and len(summary_sentences(match["detail"])) > 1 for match in theme_lines)):
                raise EmemError("E_CANDIDATE_INVALID")
            by_key[row["project"]] = {"project": row["project"], "summary": summary}

        prefix = ordered[:len(by_key)]
        if (ordered and not prefix) or set(prefix) != by_key.keys():
            raise EmemError("E_CANDIDATE_INVALID")
        brief = {"preferences": _compact_text(body["preferences"], allowed_paths, limit),
                 "workstreams": [by_key[key] for key in prefix]}
        omitted = len(prefix) < len(ordered)
    if max(conservative_units(canonical_json(body)), conservative_units(canonical_json(brief))) > limit:
        raise EmemError("E_CANDIDATE_INVALID")
    return CompactResult(canonical_json(brief), tuple(relations), omitted)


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
