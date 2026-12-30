"""
基于真人直接证据的确定性本地规则蒸馏器。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import re

from ..briefs import CLOSED_TASK, OPEN_TASK, TASK_CODE, UNCERTAIN_CLOSE
from ..models import EvidencePacket, Kind, Limits
from ..preprocess import REDACTED
from ..util import conservative_units, normalize_text
from ..validation import EVIDENCE_CLAUSE, MAX_FACT_BYTES, evidence_sentences, preference_statements
from .base import ProviderResponse

PATTERNS = (
    (Kind.TASK, r"(?:^【(?:已完成|已取消|已关闭|已解决|已结案|已闭环)】|^待办|^下一步|^待续|稍后需要|后续需要|^to[- ]?do\b|^next step\b)"),
    (Kind.DECISION, r"(?:决定|定为|定了|就选|就用|确定采用|确认采用|最终采用|^decision\b|\bwe (?:decided|will use)\b)"),
    (Kind.RULE, r"(?:必须|禁止|务必|一律|不得|不要|以后(?:都|要)|始终|\b(?:must|never|always|required)\b)"),
)
WHETHER_OBJECT = re.compile(
    r".*(?:检查|核对|核验|确认|验证|判断|检测|查看|记录|说明)"
    r"(?:(?:[^,，。;；、?？!！：.:]|[.:](?=\w)){0,12}|\s*[A-Za-z0-9_]+(?:[._/:-][A-Za-z0-9_]+)+)"
)


def _task_status_suffix(sentence: str, task: str) -> bool:
    """
    仅承认状态或跟进开头的短句，不把其他工单的状态绑到当前任务。

    @param sentence 紧邻任务且不能单独分类的分句。
    @param task 当前任务完整正文。
    @return 是否为该任务的状态补充。
    """
    if REDACTED in sentence or set(TASK_CODE.findall(sentence)).difference(TASK_CODE.findall(task)):
        return False
    uncertain = UNCERTAIN_CLOSE.match(sentence)
    return bool(CLOSED_TASK.match(sentence) or OPEN_TASK.match(sentence)
                or uncertain and (uncertain[0] == "尚需" or CLOSED_TASK.search(sentence)))


def extract_explicit_statements(text: str):
    """
    提取明确声明并排除独立的数字和短确认词；不以半角句点拆分代码标识。

    @param text 已清洁的真人证据。
    @return 按原文次序产生类型与完整声明，保留标点及任务状态补充。
    """
    preferences = set(preference_statements(text))
    confirmed = set(evidence_sentences(text))
    selected = []
    for match in EVIDENCE_CLAUSE.finditer(text):
        sentence = match[0].strip()
        token = sentence.strip(" \t\r\n。.!！?？,，;；:：").casefold()
        if not token or token.isdecimal() or token in {
            "好", "好的", "是", "是的", "嗯", "收到", "确认", "可以", "不要", "必须", "禁止", "不得", "务必", "ok",
        }:
            continue

        kind = None
        if sentence in preferences:
            kind = Kind.PREFERENCE
        elif sentence in confirmed:
            statement, whether, _ = sentence.partition("是否")
            if not whether or WHETHER_OBJECT.fullmatch(statement.rstrip()):
                kind = next((k for k, pattern in PATTERNS if re.search(pattern, statement, re.IGNORECASE)), None)
        if kind is not None:
            selected.append((kind, match.start(), match.end()))
        elif selected and selected[-1][0] == Kind.TASK:
            _, start, end = selected[-1]
            if text[end:match.start()].strip() in {"；", ";"} and _task_status_suffix(sentence, text[start:end]):
                if conservative_units(text[start:match.end()].strip()) <= MAX_FACT_BYTES:
                    selected[-1] = (Kind.TASK, start, match.end())
                else:
                    selected.pop()
    for kind, start, end in selected:
        yield kind, text[start:end].strip()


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
