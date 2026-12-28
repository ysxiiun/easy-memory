"""
本机来源适配器及增量读取批次的契约。

@since 2026-12-28
@author Easy Coding With Qoder
"""

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Protocol

from ..models import ProjectRef, SessionSnapshot, SourceCursor


@dataclass(frozen=True, slots=True)
class SourceBatch:

    """
    受保护的来源批次；只有完整批次允许提交复合游标。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    cursor: SourceCursor

    threads: tuple[SessionSnapshot, ...]

    skipped: Mapping[str, int]

    complete: bool = True

    reconciled: bool = False

    reset: bool = False


@dataclass(frozen=True, slots=True)
class SourceCapabilities:

    """
    安全读取模式、所需表数与可诊断的阻塞码。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    mode: str

    tables: int = 0

    json: bool = False

    error: str | None = None

    missing: tuple[str, ...] = ()


class SourceAdapter(Protocol):

    """
    只返回受控来源视图，不能接触事实、预算与蒸馏器。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    name: str

    def discover(self) -> Iterable[ProjectRef]:
        """
        枚举大小轻量的项目清单，包含可诊断排除结果。

        @return 来源项目迭代器。
        @throws EmemError 数据源不可用、不兼容或暂缓。
        """
        ...

    def scan_incremental(self, project: ProjectRef, cursor: SourceCursor | None, *, now_ms: int,
                         pending_threads: set[str], reconcile: bool,
                         known: Mapping[str, int] | None = None) -> Iterator[SourceBatch]:
        """
        增量分页，与待观察和需对账的会话取并集。

        @param project 当前可用项目。
        @param cursor 已提交的高水位，None 表示首次。
        @param now_ms 本次观察时间。
        @param pending_threads 待观察线程 ID。
        @param reconcile 是否扫描全部线程元数据。
        @param known 已知线程及原更新时间，供轻量对账跳过未变化正文。
        @return 以独立只读快照采集的批次。
        @throws EmemError 来源批次不完整或暂时不可读。
        """
        ...

    def read_thread(self, project: ProjectRef, thread_id: str) -> SessionSnapshot | None:
        """
        在外发前重新读取线程，并复核项目边界。

        @param project 已登记的来源项目。
        @param thread_id 线程定位。
        @return 当前快照；确认记录消失时返回 None。
        @throws EmemError 无法建立完整快照。
        """
        ...

    def check(self) -> SourceCapabilities:
        """
        只检查读取保护和投影契约，不发出模型请求。

        @return 来源能力及诊断。
        """
        ...
