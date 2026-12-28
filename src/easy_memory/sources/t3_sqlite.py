"""
本机 T3 会话的来源分类、消息选择与复合增量分页。

@since 2026-12-28
@author Easy Coding With Qoder
"""

from collections import Counter, defaultdict
from dataclasses import replace
from datetime import UTC
from pathlib import Path

from ..config import Config, project_ignored
from ..errors import EmemError
from ..models import ProjectRef, SessionSnapshot, SourceCursor, SourceMessage
from ..util import iso_time, parse_time
from .base import SourceBatch, SourceCapabilities
from .t3_reader import local_filesystem, protected_read, reading_mode, source_file

BUSY = {"preparing", "queued", "starting", "running", "waiting"}
TERMINAL = {"completed", "interrupted", "failed", "cancelled", "rolled_back"}


def is_local_project(raw: str, roots: list[str] | tuple[str, ...]) -> Path | None:
    """
    将本机工作区化为真实路径，拒绝网络路径、越界符号链接和不存在的目录。

    @param raw 来源提供的绝对工作区路径。
    @param roots 明确允许的本机根目录。
    @return 已验证的真实路径或 None。
    """
    if not isinstance(raw, str) or not raw.startswith("/") or raw.startswith("//") or "://" in raw:
        return None
    try:
        root = Path(raw).resolve(strict=True)
        if root.is_dir() and local_filesystem(root):
            for item in roots:
                try:
                    base = Path(item).expanduser().resolve(strict=True)
                except (OSError, ValueError, RuntimeError):
                    continue
                if root.is_relative_to(base):
                    return root
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def classify_thread(row: dict) -> str | None:
    """
    以独立来源标志排除跨机、非主线、不可证实的历史和已删除线程。

    @param row 固定线程投影字段，不含原始 payload。
    @return 排除原因或 None；无法证明边界的 fork 不回灌继承内容。
    """
    if not row["valid"]:
        return "invalid_payload"
    flags = (
        (row["deleted_at"] is not None, "thread_deleted"),
        (row["thread_id"].startswith("thread:import:"), "remote_import"),
        (row["linked"], "linked_origin"),
        (row["handoff"], "cross_environment_handoff"),
        (row["delegated"] or row["thread_id"].startswith("thread:delegated-task:"), "delegated_thread"),
        (row["remote_launch"] or row["remote_workflow"], "remote_launch"),
        (row["rel"] == "subagent", "subagent_lineage"),
        (row["is_child"], "subagent_table"),
        (row["side_chat"] or row["workflow_step"], "non_primary_thread"),
        (row["rel"] == "fork" or row["forked"], "fork_history_unresolved"),
        (row["history"] not in {None, "", "local", "native", "provider_handoff"} or row["rel"] not in {None, ""},
         "untrusted_import"),
    )
    return next((reason for flag, reason in flags if flag), None)


def _time(value) -> int:
    """
    解析 T3 的带时区投影时间，不以无效时间推进游标。

    @param value SQLite 列中的时间值。
    @return UTC 毫秒。
    @throws EmemError 不合法的投影时间。
    """
    try:
        if not isinstance(value, str):
            raise ValueError
        return parse_time(value, UTC)
    except (ValueError, EmemError):
        raise EmemError("E_SOURCE_SCHEMA", skipped={"invalid_timestamp": 1}) from None


def select_messages(row: dict) -> tuple[tuple[SourceMessage, ...], int, tuple[tuple, ...], Counter]:
    """
    保留每个完成 run 的全部真人输入和最后一条有效答复。

    @param row 同一事务读取的线程、run 和候选消息。
    @return 消息、最后活动时间、运行状态摘要及跳过计数。
    @throws EmemError 完成 run 存在损坏消息，当前批次不能确认。
    """
    by_run = defaultdict(list)
    skipped = Counter()
    activity = _time(row["updated_at"])
    for message in row["messages"]:
        if not message["valid"]:
            raise EmemError("E_SOURCE_SCHEMA", skipped={"invalid_payload": 1})
        body = message["body"]
        if not body or not body.strip():
            skipped["ineligible_message"] += 1
            continue
        by_run[message["run_id"]].append(message)
    selected = []
    markers = []
    for run in row["runs"]:
        run_id = run["run_id"]
        status = run["status"]
        finished = _time(run["completed_at"]) if run["completed_at"] is not None else 0
        markers.append((run_id, status, finished))
        if status != "completed" or not finished:
            skipped["unfinished_run"] += 1
            continue
        group = by_run[run_id]
        users = [m for m in group if m["role"] == "user"]
        reply = next((m for m in reversed(group) if m["role"] == "assistant"), None)
        if not users or reply is None:
            skipped["unpaired_run"] += 1
            continue
        activity = max(activity, finished)
        for m in (*users, reply):
            occurred = _time(m["created_at"])
            updated = _time(m["updated_at"]) if m["updated_at"] is not None else occurred
            activity = max(activity, occurred, updated)
            selected.append(SourceMessage(m["message_id"], run_id, run["ordinal"], run["provider"], m["role"],
                                          occurred, updated, m["body"]))
    return tuple(selected), activity, tuple(markers), skipped


def _snapshot(row: dict) -> tuple[SessionSnapshot, Counter]:
    """
    将原始白名单投影转换为可观察的线程快照。

    @param row 单线程的固定投影。
    @return 快照及该线程的跳过计数。
    @throws EmemError 投影内容不完整，游标不得跨过此记录。
    """
    updated = _time(row["updated_at"])
    reason = classify_thread(row)
    if reason == "invalid_payload":
        raise EmemError("E_SOURCE_SCHEMA", skipped={reason: 1})
    if reason:
        return SessionSnapshot(row["thread_id"], updated, updated, excluded=reason), Counter({reason: 1})
    messages, activity, markers, skipped = select_messages(row)
    busy = (any(row[key] for key in ("approval", "approvals", "input", "blocked", "authorization", "child_busy"))
            or any(status not in TERMINAL for _, status, _ in markers))
    return SessionSnapshot(row["thread_id"], updated, activity, messages, busy, markers=markers), skipped


class T3SQLiteAdapter:

    """
    只读取本机 T3 投影，不访问远端表或从旧转录推断真人身份。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    name = "t3_sqlite"

    def __init__(self, config: Config):
        """
        绑定本次命令所用的源设置；构造时不读取 SQLite。

        @param config 已校验的运行配置。
        @return 无。
        """
        self.settings = config.source

    def _read(self, op: str, **params):
        """
        通过已验证的文件和操作读取一批来源数据。

        @param op 固定读取类型。
        @param params 读取类型所需参数。
        @return IPC 返回的白名单数据。
        @throws EmemError 无法安全读取或来源 schema 不兼容。
        """
        return protected_read(source_file(self.settings["path"]), self.settings["busy_timeout_ms"], op, **params)

    def _project(self, row: dict) -> ProjectRef:
        """
        根据工作区、本机根和黑名单判定项目是否可采集。

        @param row 固定的项目投影。
        @return 本机项目映射或携带排除原因的映射。
        """
        external_id, name = row["project_id"], row["title"]
        root = is_local_project(row["workspace_root"], self.settings["local_roots"])
        if row["deleted_at"] is not None:
            reason = "project_deleted"
        elif project_ignored(self.settings["ignore_projects"], external_id, name, root):
            reason = "ignored_project"
        else:
            reason = None if root else "nonlocal_workspace"
        return ProjectRef(self.name, external_id, name, root, reason)

    def discover(self):
        """
        通过受保护快照读取轻量项目投影，保留被排除项目的诊断原因。

        @return 本机项目与排除项的元组。
        @throws EmemError 无法建立安全的来源快照。
        """
        return tuple(self._project(row) for row in self._read("projects"))

    def check(self) -> SourceCapabilities:
        """
        实际尝试受保护的短快照，报告表列诊断而非仅检查路径。

        @return 成功能力或带稳定错码的诊断。
        """
        mode = "unavailable"
        try:
            path = source_file(self.settings["path"])
            mode = reading_mode(path)
            result = protected_read(path, self.settings["busy_timeout_ms"], "check")
            return SourceCapabilities(mode, **result)
        except EmemError as exc:
            return SourceCapabilities(mode, error=exc.code, missing=tuple(exc.details.get("missing", ())))

    def read_thread(self, project: ProjectRef, thread_id: str) -> SessionSnapshot | None:
        """
        在同一快照再验项目授权边界与线程；被迁移的根不复用旧任务。

        @param project 已入库的项目范围。
        @param thread_id 已入队的线程。
        @return 当前可处理快照；项目失效或记录消失则返回 None。
        @throws EmemError 受保护来源不可读或不完整。
        """
        result = self._read("thread", project=project.external_id, id=thread_id)
        if not result["projects"] or not result["threads"]:
            return None
        current = self._project(result["projects"][0])
        if current.excluded or current.root != project.root:
            return None
        return _snapshot(result["threads"][0])[0]

    def scan_incremental(self, project: ProjectRef, cursor: SourceCursor | None, *, now_ms: int,
                         pending_threads: set[str], reconcile: bool, known=None):
        """
        向前以复合键分页，再补读未出现的待观察线程；对账仅补读变化正文。

        @param project 本机可用项目。
        @param cursor 历史高水位。
        @param now_ms 调用者的统一观察时间。
        @param pending_threads 独立于重叠窗口的待观察会话。
        @param reconcile 是否检查全项目线程存在性及时间逆转。
        @param known 现有会话 ID 到源更新时间的映射；策略改变时传 None 强制复核。
        @return 独立提交的批次，最后一批才能标记完整对账。
        @throws EmemError 来源批次损坏、不能安全读取或对账补读与元数据不一致。
        """
        if project.excluded:
            return
        cursor = cursor or SourceCursor()
        low_ms = max(0, cursor.high_at - self.settings["overlap_seconds"] * 1000)
        low = iso_time(low_ms, UTC).replace("+00:00", "Z") if low_ms and not reconcile else ""
        at, last_id = "", ""
        appeared = set()
        high = SourceCursor() if reconcile else cursor
        step = self.settings["batch_size"]
        external = project.external_id

        while True:
            rows = self._read("metadata" if reconcile else "page", project=external,
                              low=low, at=at, id=last_id, limit=step)
            if not rows:
                break
            at, last_id = rows[-1]["updated_at"], rows[-1]["thread_id"]
            members = {r["thread_id"] for r in rows}
            if reconcile:
                expected = {}
                for row in rows:
                    key, updated, deleted = row["thread_id"], row["updated_at"], row["deleted_at"]
                    stamp = _time(updated)
                    if known is None or deleted is not None or stamp != known.get(key) or stamp >= low_ms or key in pending_threads:
                        expected[key] = (updated, deleted)
                rows = self._read("ids", project=external, ids=list(expected)) if expected else []
                observed = {r["thread_id"]: (r["updated_at"], r["deleted_at"]) for r in rows}
                if observed != expected:
                    raise EmemError("E_SOURCE_DEFERRED", skipped={"reconcile_snapshot_changed": 1})
            high = max(high, SourceCursor(_time(at), last_id))
            appeared.update(members)
            # 对账只有全部页及缺失复核完成后，才能提交新的高水位。
            yield self._batch(rows, cursor if reconcile else high)
            if len(members) < step:
                break

        missing = (set(known or {}) if reconcile else pending_threads) - appeared
        missing_ordered = sorted(missing)
        for i in range(0, len(missing_ordered), step):
            ids = missing_ordered[i:i + step]
            rows = self._read("ids", project=external, ids=ids)
            batch = self._batch(rows, cursor if reconcile else high)
            absent = sorted(set(ids) - {r["thread_id"] for r in rows})
            removed = tuple(SessionSnapshot(key, (known or {}).get(key, 0), 0, excluded="thread_missing") for key in absent)
            skipped = Counter(batch.skipped)
            if removed:
                skipped["thread_missing"] += len(removed)
            yield replace(batch, threads=batch.threads + removed, skipped=skipped)
        if reconcile:
            yield SourceBatch(high, (), {}, reconciled=True, reset=high < cursor)

    @staticmethod
    def _batch(rows: list[dict], cursor: SourceCursor) -> SourceBatch:
        """
        解析完整页，损坏行只形成诊断，整页不提交。

        @param rows 同一快照中的行列表。
        @param cursor 此页可确认的高水位。
        @return 附状态和跳过原因的批次。
        """
        snapshots, skipped = [], Counter()
        complete = True
        for row in rows:
            try:
                snapshot, reasons = _snapshot(row)
                snapshots.append(snapshot)
                skipped.update(reasons)
            except EmemError as exc:
                complete = False
                skipped.update(exc.details.get("skipped", {"invalid_payload": 1}))
        return SourceBatch(cursor, tuple(snapshots), skipped, complete=complete)
