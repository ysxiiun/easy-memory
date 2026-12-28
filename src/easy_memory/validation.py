"""
模型候选的严格 JSON、证据和正文校验。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
import math
import re

from .errors import EmemError
from .models import CandidateFact, Evidence, EvidencePacket, Kind, Usage
from .preprocess import extract_paths, sanitize_text
from .util import conservative_units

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
