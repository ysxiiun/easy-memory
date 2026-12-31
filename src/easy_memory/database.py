"""
独立记忆库的 SQLite 连接、能力和短事务边界。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .errors import EmemError
from .schema import SCHEMA_VERSION, migrate, schema_version


def _connect(path: Path, *, writable: bool) -> sqlite3.Connection:
    """
    打开现有数据库并设置只属于本连接的安全选项。

    @param path 已校验的绝对库路径。
    @param writable 是否允许 SQLite 写入。
    @return 自动提交模式连接，调用者负责关闭。
    @throws EmemError 库不存在或 sidecar 为符号链接。
    """
    if not path.is_file():
        raise EmemError("E_NOT_INITIALIZED")
    if any(Path(str(path) + suffix).is_symlink() for suffix in ("-wal", "-shm", "-journal")):
        raise EmemError("E_STORAGE")
    mode = "rw" if writable else "ro"
    con = sqlite3.connect(path.as_uri() + f"?mode={mode}", uri=True, isolation_level=None, timeout=1)
    try:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("PRAGMA busy_timeout=1000")
        con.execute("PRAGMA temp_store=MEMORY")
        if writable:
            con.execute("PRAGMA synchronous=NORMAL")
        else:
            con.execute("PRAGMA query_only=ON")
        return con
    except BaseException:
        con.close()
        raise


def connect_read(path: Path) -> sqlite3.Connection:
    """
    打开只读库，不迁移、不初始化，也不等待命令写锁。

    @param path 当前记忆库绝对路径。
    @return 只读连接，调用者负责关闭。
    @throws EmemError 未初始化或版本不兼容。
    """
    con = _connect(path, writable=False)
    try:
        version = schema_version(con)
        if not 1 <= version <= SCHEMA_VERSION:
            raise EmemError("E_SCHEMA_VERSION" if version else "E_NOT_INITIALIZED")
        return con
    except BaseException:
        con.close()
        raise


def connect_write(path: Path, *, initialize: bool = False, on_migrate=None, upgrade: bool = True) -> sqlite3.Connection:
    """
    打开持锁写连接；仅初始化可建库和启用 WAL，普通写入默认升级旧库。

    @param path 当前记忆库绝对路径。
    @param initialize 是否允许初始化以及设置 WAL。
    @param on_migrate 从既有版本成功迁移后可执行的文件同步回调。
    @param upgrade 普通写入是否允许升级既有库。
    @return 写连接，调用者负责关闭。
    @throws EmemError 未初始化、版本不兼容、迁移失败或无法启用 WAL。
    """
    if initialize and not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
    con = _connect(path, writable=True)
    try:
        version = schema_version(con)
        if version > SCHEMA_VERSION:
            raise EmemError("E_SCHEMA_VERSION")
        if not version and not initialize:
            raise EmemError("E_NOT_INITIALIZED")
        if version < SCHEMA_VERSION and (initialize or upgrade):
            migrate(con)
            if version and on_migrate is not None:
                on_migrate()
        if initialize and con.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() != "wal":
            raise EmemError("E_STORAGE")
        return con
    except sqlite3.Error:
        con.close()
        raise EmemError("E_STORAGE") from None
    except BaseException:
        con.close()
        raise


@contextmanager
def transaction(con: sqlite3.Connection):
    """
    使用显式写事务，异常时回滚，不能跨外部调用持有。

    @param con 自动提交模式写连接。
    @return 管理短事务的上下文。
    """
    con.execute("BEGIN IMMEDIATE")
    try:
        yield con
        con.commit()
    except BaseException:
        con.rollback()
        raise


def check_features() -> dict:
    """
    在内存库验证 SQLite JSON 和两个 FTS5 tokenizer。

    @return SQLite 版本和布尔能力，不接触运行目录。
    """
    con = sqlite3.connect(":memory:")
    result = {"version": sqlite3.sqlite_version}
    try:
        for tokenizer in ("trigram", "unicode61"):
            try:
                con.execute(f"CREATE VIRTUAL TABLE f_{tokenizer} USING fts5(text,tokenize='{tokenizer}')")
                result[tokenizer] = True
            except sqlite3.Error:
                result[tokenizer] = False
        try:
            result["json"] = bool(con.execute("SELECT json_valid('{}')").fetchone()[0])
        except sqlite3.Error:
            result["json"] = False
        return result
    finally:
        con.close()


def bump_revision(con: sqlite3.Connection) -> None:
    """
    在事实变更的同一事务标记受管视图待重建。

    @param con 当前事务的连接。
    @return 无。
    """
    con.execute("UPDATE view_state SET revision=revision+1 WHERE id=1")


def mark_global_pending(con: sqlite3.Connection) -> None:
    """
    持久记录全局待刷新，不影响现有正文、基线及正式时间。

    @param con 基础变更所在的写事务。
    @return 无。
    """
    con.execute("""
        INSERT INTO briefs(project_id,pending_global) VALUES(1,1)
        ON CONFLICT(project_id) DO UPDATE SET pending_global=1 WHERE briefs.pending_global=0
        """)


def invalidate_briefs(con: sqlite3.Connection, project_ids: set[int], *, include_global: bool = True) -> None:
    """
    仅为显式治理或零输入清空正文；保留正式基线和时间，由调用方同步视图修订。

    @param con 当前写事务。
    @param project_ids 受影响的内部项目 ID 集合。
    @param include_global 是否连带清空全局；项目输入归零并不自动使全局失效。
    @return 无。
    """
    if not project_ids:
        return
    scopes = project_ids | {1} if include_global else project_ids
    con.executemany("""
        UPDATE briefs SET brief_json=NULL, source_hash=NULL, generated_at=NULL, provider=NULL,
          mode=NULL, fallback_reason=NULL, limited=0 WHERE project_id=? AND brief_json IS NOT NULL
        """, ((pid,) for pid in scopes))
