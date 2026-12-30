"""
采集、治理和蒸馏之间传递的不可变数据结构。

@since 2026-12-28
@author Easy Coding With Qoder
"""

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

GLOBAL_BRIEF_BYTES = 10_000
PROJECT_BRIEF_BYTES = 20_000
WORKSTREAM_SUMMARY_BYTES = 1_200
BRIEF_RESPONSE_BYTES = 40_000
GLOBAL_DISPLAY_BYTES = 38_000
GLOBAL_PROFILE_BYTES = 3_200
PROJECT_ENTRIES = 10


def recency_key(latest: int, project_key: str) -> tuple[int, str]:
    """
    固定项目主线的最近活跃度次序，同毫秒时按匿名键排列。

    @param latest 当前合格事实的最大发生时间。
    @param project_key 项目的匿名键。
    @return 由热到冷的升序排序键。
    """
    return -latest, project_key


class Kind(StrEnum):

    """
    入库与检索共同支持的事实种类。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    DECISION = "decision"

    TASK = "task"

    PREFERENCE = "preference"

    INCIDENT = "incident"

    RULE = "rule"

    NOTE = "note"


@dataclass(frozen=True, slots=True)
class ProjectRef:

    """
    来源项目标识、名称、已验证的根目录及排除原因。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    source: str

    external_id: str

    name: str

    root: Path | None

    excluded: str | None = None


@dataclass(frozen=True, slots=True, order=True)
class SourceCursor:

    """
    按更新时间和线程 ID 排序的复合游标。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    high_at: int = 0

    high_id: str = ""


@dataclass(frozen=True, slots=True)
class SourceMessage:

    """
    来源投影筛选后的消息及定位，正文尚未经过脱敏。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    message_id: str

    run_id: str

    ordinal: int

    provider: str

    role: str

    occurred_at: int

    source_updated: int

    text: str


@dataclass(frozen=True, slots=True)
class SessionSnapshot:

    """
    同一只读快照中取得的线程、阻塞与符合来源约束的消息。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    thread_id: str

    source_updated: int

    last_activity: int

    messages: tuple[SourceMessage, ...] = ()

    busy: bool = False

    excluded: str | None = None

    markers: tuple[tuple, ...] = ()


@dataclass(frozen=True, slots=True)
class Evidence:

    """
    任务固定编号及经过脱敏的正文，内库证据 ID 不外发。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    id: str

    role: str

    text: str

    event_id: int = 0


@dataclass(frozen=True, slots=True)
class EvidencePacket:

    """
    蒸馏输入，项目仅用匿名 key，序列化不包含内库定位。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    project: str

    evidence: tuple[Evidence, ...]

    max_candidates: int = 12

    sensitive: bool = False

    def payload(self) -> dict[str, Any]:
        """
        构造允许传输的证据包，不序列化敏感分类或数据库标识。

        @return 协议 v1 的 JSON 对象。
        """
        return {
            "schema": 1,
            "project": self.project,
            "evidence": [{"id": e.id, "role": e.role, "text": e.text} for e in self.evidence],
            "allowed_kinds": list(Kind),
            "max_candidates": self.max_candidates,
        }


@dataclass(frozen=True, slots=True)
class CompactFact:

    """
    整理输入中实际发送的完整事实；时序与数据库身份只用于本地校验。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    id: int

    alias: str

    project_id: int

    kind: Kind

    origin: str

    text: str

    digest: str

    occurred_at: int

    recorded_at: int

    @property
    def order(self) -> tuple[int, int, int]:
        """
        提供业务时间、记录时间与内部 ID 构成的严格顺序。

        @return 由旧至新可比较的排序键。
        """
        return self.occurred_at, self.recorded_at, self.id


@dataclass(frozen=True, slots=True)
class CompactProject:

    """
    全局整理中单个项目的匿名输入投影及最近有效事实时间。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    key: str

    sections: tuple[tuple[str, str], ...]

    latest_at: int


@dataclass(frozen=True, slots=True)
class CompactPacket:

    """
    Stage 2 请求，完整事实编号与全局项目输入独立于 Stage 1 证据协议。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    project: str

    facts: tuple[CompactFact, ...] = ()

    projects: tuple[CompactProject, ...] = ()

    @property
    def scope(self) -> str:
        """
        以匿名全局标识区分两个输出协议。

        @return project 或 global。
        """
        return "global" if self.project == "global" else "project"

    @property
    def max_retirements(self) -> int:
        """
        根据实际完整发出的事实数计算项目淘汰额度。

        @return 全局为零；项目为四分之一向下取整，最多二十条。
        """
        return 0 if self.scope == "global" else min(20, len(self.facts) // 4)

    @property
    def max_brief_bytes(self) -> int:
        """
        按作用域区分规范 JSON 正文字节预算。

        @return 全局 10000 字节或项目 20000 字节的规范 JSON 上限。
        """
        return GLOBAL_BRIEF_BYTES if self.scope == "global" else PROJECT_BRIEF_BYTES

    def payload(self) -> dict[str, Any]:
        """
        构造允许传输的 JSON，仅发送临时事实编号和匿名项目标识。

        @return Stage 2 请求对象，不含数据库或来源定位字段。
        """
        outgoing = {
            "schema": 2, "scope": self.scope, "project": self.project,
            "facts": [{"id": f.alias, "kind": f.kind, "text": f.text, "occurred_at": f.occurred_at,
                       "manual": f.origin == "manual"} for f in self.facts],
            "previous_brief": None,
            "max_retirements": self.max_retirements, "max_brief_bytes": self.max_brief_bytes,
        }
        if self.scope == "global":
            outgoing["projects"] = [{"project": p.key, "brief": dict(p.sections), "latest_at": p.latest_at}
                                    for p in self.projects]
        return outgoing


@dataclass(frozen=True, slots=True)
class Retirement:

    """
    已校验的自动替代关系，不携带模型自由文本理由。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    old_id: int

    replaced_by: int


@dataclass(frozen=True, slots=True)
class CompactResult:

    """
    结构、引用及边界均已校验的简报及自动替代关系。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    brief_json: str

    retirements: tuple[Retirement, ...] = ()

    limited: bool = False


@dataclass(frozen=True, slots=True)
class CandidateFact:

    """
    严格校验后可提交的事实及证据映射。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    kind: Kind

    text: str

    evidence: tuple[Evidence, ...]


@dataclass(frozen=True, slots=True)
class Usage:

    """
    可确认的供应商输入和输出 token 数。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    input_tokens: int

    output_tokens: int


@dataclass(frozen=True, slots=True)
class DistillResponse:

    """
    适配器返回的不可信候选及可选用量，核心负责校验。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    payload: Any

    provider: str

    model: str = ""

    usage: Usage | None = None

    finish_reason: str | None = None


@dataclass(frozen=True, slots=True)
class Limits:

    """
    一次蒸馏的证据、输入、输出、响应和时间边界。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    max_evidence: int = 12

    max_candidates: int = 12

    max_input_tokens: int = 48000

    max_output_tokens: int = 8192

    timeout_seconds: int = 60

    max_response_bytes: int = 262144


@dataclass(frozen=True, slots=True)
class CommandResult:

    """
    命令产生的数据和可选稳定错误码。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    data: dict[str, Any]

    error: str | None = None
