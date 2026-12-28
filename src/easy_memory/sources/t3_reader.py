"""
T3 投影固定查询与活动 WAL 的受保护只读工作进程。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import ctypes
import json
import os
import sqlite3
import stat
import struct
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

from ..errors import EmemError
from ..util import canonical_json

PROJECTS = "projection_projects"
THREADS = "orchestration_v2_projection_threads"
RUNS = "orchestration_v2_projection_runs"
MESSAGES = "orchestration_v2_projection_messages"
SUBAGENTS = "orchestration_v2_projection_subagents"
REQUIRED = {
    PROJECTS: "project_id workspace_root title deleted_at",
    THREADS: "thread_id project_id updated_at deleted_at payload_json",
    RUNS: "run_id thread_id ordinal provider status requested_at completed_at",
    MESSAGES: "message_id thread_id run_id role streaming created_at updated_at payload_json",
    SUBAGENTS: "child_thread_id thread_id status",
}
SANDBOX = Path("/usr/bin/sandbox-exec")
PROFILE = "(version 1)(allow default)(deny file-write*)(deny network*)"
MAX_IPC_BYTES = 16 * 1024 * 1024
THREAD_FLAGS = {
    "rel": "lineage.relationshipToParent",
    "history": "historyOrigin",
    "side_chat": "lineage.sideChat",
    "workflow_step": "lineage.workflowStep",
}
THREAD_MARKERS = {
    "linked": "linkOrigin", "handoff": "handoff", "delegated": "delegatedFrom",
    "remote_launch": "launchedFrom.environmentId", "remote_workflow": "workflowRun.environmentId",
    "forked": "forkedFrom", "approval": "pendingApproval", "approvals": "pendingApprovals[0]",
    "input": "pendingUserInput", "blocked": "blockedOn", "authorization": "awaitingApproval",
    "compaction": "idleCompaction",
}
MESSAGE_MARKERS = (
    "scheduledTaskId", "senderThreadId", "linkedSender", "notification", "idleCompaction",
    "workflowScript", "progress", "isProgress", "toolOutput", "automatedMaintenance", "memoryEngine",
)


def local_filesystem(path: Path) -> bool:
    """
    检查文件系统的本机性；macOS 用 Darwin statfs 的 MNT_LOCAL。

    @param path 已解析且存在的本机候选路径。
    @return 是否可以确认不是网络挂载。
    """
    try:
        flags = os.statvfs(path).f_flag
        if hasattr(os, "ST_LOCAL"):
            return bool(flags & os.ST_LOCAL)
        if sys.platform == "darwin":
            # Darwin 64 位 statfs 的 f_flags 是偏移 64 的 uint32。
            buffer = ctypes.create_string_buffer(4096)
            libc = ctypes.CDLL(None)
            statfs = getattr(libc, "statfs$INODE64", libc.statfs)
            return statfs(os.fsencode(path), buffer) == 0 and bool(struct.unpack_from("=I", buffer, 64)[0] & 0x1000)
        if sys.platform.startswith("linux"):
            buffer = ctypes.create_string_buffer(4096)
            if ctypes.CDLL(None).statfs(os.fsencode(path), buffer) != 0:
                return False
            # 只接受已知的本地文件系统类型，未知及用户态挂载保守跳过。
            fs_type = ctypes.c_ulong.from_buffer(buffer).value & 0xffffffff
            return fs_type in {0xEF53, 0x9123683E, 0x58465342, 0x2FC12FC1, 0x01021994, 0x794C7630, 0xF2F52010}
    except (OSError, ValueError):
        pass
    return False


def source_file(value: str) -> Path:
    """
    验证来源是本机普通文件，不跟随文件自身或 sidecar 的符号链接。

    @param value 配置的来源路径。
    @return 来源文件的真实路径。
    @throws EmemError 文件不存在、不安全或暂时无法访问。
    """
    if value.startswith(("//", "\\")) or "://" in value:
        raise EmemError("E_SOURCE_UNAVAILABLE")
    try:
        raw = Path(value).expanduser()
        path = raw.resolve(strict=True)
        if raw.is_symlink() or not stat.S_ISREG(path.stat().st_mode) or not local_filesystem(path):
            raise EmemError("E_SOURCE_UNAVAILABLE")
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(path) + suffix)
            if sidecar.is_symlink() or (sidecar.exists() and not sidecar.is_file()):
                raise EmemError("E_SOURCE_DEFERRED")
        return path
    except (FileNotFoundError, NotADirectoryError, ValueError):
        raise EmemError("E_SOURCE_UNAVAILABLE") from None
    except (OSError, RuntimeError):
        raise EmemError("E_SOURCE_DEFERRED") from None


def reading_mode(path: Path) -> str:
    """
    选择操作系统强制禁写的读取边界，不回退到不受保护的 WAL。

    @param path 已验证的来源文件。
    @return sandbox 或 readonly_mount。
    @throws EmemError 无法保证不修改来源数据。
    """
    if sys.platform == "darwin" and SANDBOX.is_file():
        return "sandbox"
    if os.statvfs(path).f_flag & os.ST_RDONLY:
        return "readonly_mount"
    raise EmemError("E_SOURCE_DEFERRED")


@contextmanager
def open_source(path: Path, busy_ms: int):
    """
    在已受保护的进程或只读挂载内打开同批次快照。

    @param path 规范化的来源绝对路径。
    @param busy_ms SQLite 忙锁等待毫秒数。
    @return 显式只读事务上下文。
    @throws sqlite3.Error 无法建立快照或执行固定查询。
    """
    con = sqlite3.connect(path.as_uri() + "?mode=ro&cache=private", uri=True,
                          isolation_level=None, timeout=busy_ms / 1000)
    try:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA temp_store=MEMORY")
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute(f"PRAGMA busy_timeout={busy_ms}")
        con.execute("BEGIN")
        yield con
        con.commit()
    finally:
        con.close()


def check_schema(con: sqlite3.Connection) -> None:
    """
    核验必需的物理投影表、列以及 SQLite JSON 能力。

    @param con 现有的来源快照。
    @return 无。
    @throws EmemError 来源不兼容，missing 仅含有固定表列名。
    """
    tables = {row[0] for row in con.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    missing = []
    for table, columns in REQUIRED.items():
        if table not in tables:
            missing.append(table)
            continue
        actual = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
        missing.extend(f"{table}.{col}" for col in columns.split() if col not in actual)
    if missing:
        raise EmemError("E_SOURCE_SCHEMA", missing=missing)
    try:
        con.execute("SELECT json_valid('{}')").fetchone()
    except sqlite3.Error:
        raise EmemError("E_SOURCE_SCHEMA", missing=["sqlite_json"]) from None


def _json_value(raw: str, path: str) -> str:
    """
    构造只在合法 JSON 上求值的固定投影表达式。

    @param raw 写死在查询中的表别名和 JSON 列。
    @param path 程序定义的 JSON 白名单路径。
    @return 固定 SQL 表达式。
    """
    return f"CASE WHEN json_valid({raw}) THEN json_extract({raw},'$.{path}') END"


def _thread_rows(con: sqlite3.Connection, project: str, ids: list[str]) -> list[dict]:
    """
    读取指定线程和同一快照内的必要 run/message 白名单字段。

    @param con 来源快照。
    @param project 绑定的项目 ID。
    @param ids 一页线程 ID，绑定参数而非拼接值。
    @return 仅包含来源分类元数据和允许的候选正文。
    """
    if not ids:
        return []
    expressions = [f"{_json_value('t.payload_json', path)} AS {name}" for name, path in THREAD_FLAGS.items()]
    expressions += [f"coalesce({_json_value('t.payload_json', path)} NOT IN ('',0),0) AS {name}"
                    for name, path in THREAD_MARKERS.items()]
    fields = ",".join(expressions)
    placeholders = ",".join("?" for _ in ids)
    threads = con.execute(f"""
        SELECT t.thread_id,t.updated_at,t.deleted_at,{fields},
          CASE WHEN json_valid(t.payload_json) THEN json_type(t.payload_json)='object' ELSE 0 END AS valid,
          EXISTS(SELECT 1 FROM {SUBAGENTS} s WHERE s.child_thread_id=t.thread_id) AS is_child,
          EXISTS(SELECT 1 FROM {SUBAGENTS} s WHERE s.thread_id=t.thread_id
                 AND s.status IN ('preparing','queued','starting','running','waiting','pending')) AS child_busy
        FROM {THREADS} t WHERE t.project_id=? AND t.thread_id IN ({placeholders})
        ORDER BY t.updated_at,t.thread_id
        """, (project, *ids))
    from .t3_sqlite import classify_thread

    rows = []
    for thread in threads:
        row = dict(thread)
        if row["valid"] and not classify_thread(row):
            row["runs"] = [dict(r) for r in con.execute(f"""
                SELECT run_id,ordinal,provider,status,requested_at,completed_at
                FROM {RUNS} WHERE thread_id=? ORDER BY ordinal,run_id
                """, (row["thread_id"],))]
            row["messages"] = _message_rows(con, row["thread_id"])
        rows.append(row)
    return rows


def _message_rows(con: sqlite3.Connection, thread_id: str) -> list[dict]:
    """
    只取完成 run 的消息白名单，禁止把完整 payload 传给父进程。

    @param con 同批次的来源快照。
    @param thread_id 绑定的线程 ID。
    @return 固定元数据和合格的候选正文，包含无效 JSON 标记。
    """
    clauses = " AND ".join(f"coalesce({_json_value('m.payload_json', key)} IN ('',0),1)" for key in MESSAGE_MARKERS)
    return [dict(row) for row in con.execute(f"""
        SELECT m.message_id,m.run_id,m.role,m.created_at,m.updated_at,
          json_valid(m.payload_json) AS valid,
          CASE WHEN json_valid(m.payload_json) THEN
            CASE WHEN json_type(m.payload_json,'$.text')='text' AND m.streaming=0 AND {clauses} AND (
                (m.role='user' AND {_json_value('m.payload_json', 'createdBy')}='user') OR
                (m.role='assistant' AND {_json_value('m.payload_json', 'createdBy')}='agent'
                   AND {_json_value('m.payload_json', 'creationSource')}='provider')
            ) THEN json_extract(m.payload_json,'$.text') END
          END AS body
        FROM {MESSAGES} m JOIN {RUNS} r ON r.thread_id=m.thread_id AND r.run_id=m.run_id
        WHERE m.thread_id=? AND m.role IN ('user','assistant')
           AND r.status='completed' AND r.completed_at IS NOT NULL
        ORDER BY r.ordinal,r.run_id,m.created_at,m.message_id
        """, (thread_id,))]


def read_batch(path: Path, busy_ms: int, op: str, params: dict):
    """
    在强制只读边界内按固定操作执行一批查询并检查文件未被替换。

    @param path 规范化来源文件。
    @param busy_ms 查询忙锁上限。
    @param op 当前读取类型，非任意 SQL。
    @param params 当前读取的固定参数。
    @return 可序列化查询结果。
    @throws EmemError 来源不可读、被替换、schema 缺失或损坏。
    """
    try:
        before = path.stat()
        with open_source(path, busy_ms) as con:
            check_schema(con)
            if op == "check":
                result = {"tables": len(REQUIRED), "json": True}
            elif op in {"projects", "thread"}:
                where = " WHERE project_id=?" if op == "thread" else ""
                keys = (params["project"],) if where else ()
                result = [dict(x) for x in con.execute(f"""
                    SELECT project_id,workspace_root,title,deleted_at FROM {PROJECTS}{where} ORDER BY project_id
                    """, keys)]
                if op == "thread":
                    result = {"projects": result, "threads": _thread_rows(con, params["project"], [params["id"]])}
            elif op in {"page", "metadata"}:
                rows = [dict(x) for x in con.execute(f"""
                    SELECT thread_id,updated_at,deleted_at FROM {THREADS} WHERE project_id=:project
                    AND updated_at>=:low AND (updated_at,thread_id)>(:at,:id)
                    ORDER BY updated_at,thread_id LIMIT :limit
                    """, params)]
                result = rows if op == "metadata" else _thread_rows(con, params["project"], [x["thread_id"] for x in rows])
            elif op == "ids":
                result = _thread_rows(con, params["project"], params["ids"])
            else:
                raise EmemError("E_SOURCE_SCHEMA")
        after = path.stat()
        if (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino):
            return result
        raise EmemError("E_SOURCE_DEFERRED")
    except sqlite3.Error as exc:
        code = getattr(exc, "sqlite_errorcode", 0) & 255
        bad_schema = code in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_SCHEMA}
        raise EmemError("E_SOURCE_SCHEMA" if bad_schema else "E_SOURCE_DEFERRED") from None
    except OSError:
        raise EmemError("E_SOURCE_DEFERRED") from None


def protected_reader_main() -> None:
    """
    接受父进程传来的白名单请求，文件写入和网络由沙箱强制禁止。

    @return 无；标准输出为受限长度的 JSON 应答。
    """
    try:
        request = json.loads(sys.stdin.buffer.read(MAX_IPC_BYTES + 1))
        result = {"data": read_batch(Path(request["path"]), request["busy_ms"], request["op"], request["params"])}
    except EmemError as exc:
        result = {"error": exc.code, "details": exc.details}
    payload = canonical_json(result).encode()
    sys.stdout.buffer.write(payload if len(payload) <= MAX_IPC_BYTES else b'{"error":"E_SOURCE_DEFERRED"}')


def protected_read(path: Path, busy_ms: int, op: str, **params):
    """
    通过隔离解释器执行单次受保护查询，父进程不传递凭证环境。

    @param path 已验证的来源文件。
    @param busy_ms 源库锁等待毫秒数。
    @param op 白名单操作名。
    @param params 该操作的绑定参数。
    @return 查询的白名单结果。
    @throws EmemError 保护不可用、IPC 超限或读取失败。
    """
    try:
        if reading_mode(path) == "readonly_mount":
            return read_batch(path, busy_ms, op, params)
        code = ("import sys; sys.path.insert(0, sys.argv[1]); "
                "from easy_memory.sources.t3_reader import protected_reader_main; protected_reader_main()")
        request = canonical_json({"path": str(path), "busy_ms": busy_ms, "op": op, "params": params}).encode()
        if len(request) > MAX_IPC_BYTES:
            raise EmemError("E_SOURCE_DEFERRED")
        child = subprocess.run([str(SANDBOX), "-p", PROFILE, sys.executable, "-I", "-B", "-S", "-c", code,
                                str(Path(__file__).resolve().parents[2])], input=request, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, cwd="/", env={"PATH": "/usr/bin:/bin"},
                               timeout=max(5, busy_ms / 1000 + 5), check=True)
        if len(child.stdout) > MAX_IPC_BYTES:
            raise EmemError("E_SOURCE_DEFERRED")
        response = json.loads(child.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise EmemError("E_SOURCE_DEFERRED") from None
    if "error" in response:
        raise EmemError(response["error"], **response.get("details", {}))
    return response["data"]
