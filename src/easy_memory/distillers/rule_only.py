"""
基于真人直接证据的确定性本地规则蒸馏器。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import re

from ..models import EvidencePacket, Kind, Limits
from ..preprocess import REDACTED
from ..util import conservative_units, normalize_text
from ..validation import MAX_FACT_BYTES
from .base import ProviderResponse

PATTERNS = (
    (Kind.PREFERENCE, r"(?:我(?:更|一直)?偏好|我(?:更)?喜欢|我习惯|^偏好\s*[:：]?|^prefer\b|\bmy preference\b)"),
    (Kind.DECISION, r"(?:决定|定为|定了|就选|就用|确定采用|确认采用|最终采用|^decision\b|\bwe (?:decided|will use)\b)"),
    (Kind.TASK, r"(?:^待办|^下一步|^待续|稍后需要|后续需要|^to[- ]?do\b|^next step\b)"),
    (Kind.RULE, r"(?:必须|禁止|务必|一律|不得|不要|以后(?:都|要)|始终|\b(?:must|never|always|required)\b)"),
)
QUESTION = re.compile(
    r"(?:为什么|为何|怎么会|请问|(?:想|希望)(?:知道|了解|问)\s*是否"
    r"|能否|可否|能不能|可以吗|好吗|[吗呢么][。.!！]?$|是不是|要不要|不确定|^(?:how|should|can)\b)", re.I,
)
WHETHER_OBJECT = re.compile(
    r".*(?:检查|核对|核验|确认|验证|判断|检测|查看|记录|说明)"
    r"(?:(?:[^,，。;；、?？!！：.:]|[.:](?=\w)){0,12}|\s*[A-Za-z0-9_]+(?:[._/:-][A-Za-z0-9_]+)+)"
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


def extract_explicit_statements(text: str):
    """
    识别已定决定和显式要求，保留以短宾语或代码标识符为对象的检查句。

    @param text 已清洁的真人证据。
    @return 按原文次序产生类型与完整短句。
    """
    for match in re.finditer(r"[^。！？!?\n]+[。！？!?]?", text):
        sentence = match[0].strip()
        if (not sentence or REDACTED in sentence or sentence.endswith(("?", "？"))
                or QUESTION.search(sentence) or UNDECIDED.search(sentence)):
            continue
        if conservative_units(sentence) > MAX_FACT_BYTES:
            continue

        statement, whether, _ = sentence.partition("是否")
        if whether and not WHETHER_OBJECT.fullmatch(statement.rstrip()):
            continue
        for kind, pattern in PATTERNS:
            if re.search(pattern, statement, re.IGNORECASE):
                yield kind, sentence
                break


class RuleOnlyDistiller:

    """
    默认蒸馏路径完全在本机运行，不访问模型、网络或子进程。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    name = "rule_only"

    model = ""

    def generate(self, packet: EvidencePacket, limits: Limits) -> ProviderResponse:
        """
        按证据顺序限制独立候选数，但为已选事实保留全部真人证据。

        @param packet 脱敏后的证据包。
        @param limits 本次蒸馏限额。
        @return 供统一校验的候选响应，允许 facts 为空。
        """
        facts = {}
        maximum = min(packet.max_candidates, limits.max_candidates)
        for evidence in packet.evidence:
            if evidence.role != "user":
                continue
            for kind, text in extract_explicit_statements(evidence.text):
                key = (kind, normalize_text(text))
                if key not in facts:
                    if len(facts) >= maximum:
                        continue
                    facts[key] = {"kind": str(kind), "text": text, "evidence_ids": []}
                refs = facts[key]["evidence_ids"]
                if evidence.id not in refs:
                    refs.append(evidence.id)
        return ProviderResponse({"facts": list(facts.values())}, self.name)
