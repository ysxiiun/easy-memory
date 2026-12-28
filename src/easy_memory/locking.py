"""
保护单次命令的跨进程写锁。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import os
import time
from contextlib import contextmanager
from pathlib import Path

from .config import managed_path
from .errors import EmemError

try:
    import fcntl
except ImportError:
    fcntl = None


@contextmanager
def writer_lock(home: Path, timeout: float = 1):
    """
    取得 Home 的独占进程锁，锁文件不删除以保持所有写者共用 inode。

    @param home 已准备好 run 目录的运行根。
    @param timeout 最大等待秒数。
    @return 持有写锁的上下文。
    @throws EmemError 锁忙、平台不支持或无法打开安全锁文件。
    """
    if fcntl is None:
        raise EmemError("E_STORAGE")
    path = managed_path(home, "run/writer.lock")
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except OSError:
        raise EmemError("E_STORAGE") from None
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                delay = deadline - time.monotonic()
                if delay <= 0:
                    raise EmemError("E_BUSY") from None
                time.sleep(min(0.025, delay))
        yield
    finally:
        os.close(fd)
