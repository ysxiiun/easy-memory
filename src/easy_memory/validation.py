"""
模型候选的严格 JSON、证据和正文校验。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
import math
import re

from .errors import EmemError
from .models import CandidateFact, CompactPacket, CompactResult, Evidence, EvidencePacket, Kind, Retirement, Usage
from .preprocess import classify_sensitivity, extract_compact_paths, extract_paths, sanitize_text
from .util import canonical_json, conservative_units

PROJECT_SECTIONS = ("position", "architecture", "deliverables", "open_items")
EMPTY_SECTION = "暂无可核实记录。"
MARKUP_BLOCK = re.compile(r"(?m)^\s*(?:#{1,6}(?:\s|$)|`{3,}|~{3,}|(?:={2,}|-{2,})\s*$)")
MARKUP_LINK = re.compile(r"\[[^\[]*\]\(")

MAX_FACT_BYTES = 800
WRAPPER = re.compile(r"\A```(?:json)?[^\S\n]*\n(.*?)\n```\Z", re.DOTALL | re.IGNORECASE)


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
        if kind in {Kind.DECISION, Kind.RULE, Kind.PREFERENCE} and not any(e.role == "user" for e in evidence):
            raise EmemError("E_CANDIDATE_INVALID")
        text = fact["text"]
        approved = sanitize_text(text)
        if not approved.text or approved.sensitive or conservative_units(approved.text) > MAX_FACT_BYTES:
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
        projects, seen, work = {p.key for p in packet.projects}, set(), []
        for row in body["workstreams"]:
            if (type(row) is not dict or set(row) != {"project", "summary"} or type(row["project"]) is not str
                    or row["project"] not in projects or row["project"] in seen):
                raise EmemError("E_CANDIDATE_INVALID")
            seen.add(row["project"])
            work.append({"project": row["project"], "summary": _compact_text(row["summary"], allowed_paths, 480)})
        if projects and not work:
            raise EmemError("E_CANDIDATE_INVALID")
        brief = {"preferences": _compact_text(body["preferences"], allowed_paths, limit), "workstreams": work}
        omitted = seen != projects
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
