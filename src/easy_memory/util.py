"""
规范化时间、编码、持久化摘要及文件替换的共用工具。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import hashlib
import json
import os
import re
import tempfile
import time
import unicodedata
from datetime import datetime
from pathlib import Path

from .errors import EmemError

CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af]+")
DAY_MS = 86_400_000


def now_ms() -> int:
    """
    获取 UTC Unix 时间，不在导入时取值。

    @return 当前 UTC 毫秒。
    """
    return time.time_ns() // 1_000_000


def as_datetime(ms: int, tz=None) -> datetime:
    """
    把 UTC 毫秒转到指定时区，使用系统本地时区时保留当日夏令时。

    @param ms UTC 毫秒。
    @param tz 时区对象；None 表示系统本地时区。
    @return 带时区的日期时间。
    """
    return datetime.fromtimestamp(ms / 1000, tz).astimezone(tz)


def iso_time(ms: int | None, tz=None) -> str | None:
    """
    格式化可空时间，保留毫秒和时区。

    @param ms UTC 毫秒或 None。
    @param tz 展示时区。
    @return ISO 8601 文本或 None。
    """
    return None if ms is None else as_datetime(ms, tz).isoformat(timespec="milliseconds")


def parse_time(text: str, tz=None, *, relative_to: int | None = None) -> int:
    """
    解析显式时区 ISO 时间、日期或查询相对跨度。

    @param text 输入文本。
    @param tz 日期边界时区。
    @param relative_to 相对时间基点；None 禁用跨度输入。
    @return UTC 毫秒。
    @throws EmemError 时间非法或超出可表示范围。
    """
    groups = re.fullmatch(r"([1-9][0-9]{0,5})([dh])", text)
    if relative_to is not None and groups:
        width, unit = groups.groups()
        return max(0, relative_to - int(width) * (DAY_MS if unit == "d" else 3_600_000))
    try:
        date = datetime.fromisoformat(text)
        if date.tzinfo is None:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
                raise ValueError
            date = date.replace(tzinfo=tz) if tz is not None else date.astimezone()
        return int(date.timestamp() * 1000)
    except (ValueError, OverflowError, OSError):
        raise EmemError("E_USAGE") from None


def canonical_json(value) -> str:
    """
    以稳定字段顺序编码 JSON，供摘要和请求使用。

    @param value 可序列化值。
    @return 紧凑 UTF-8 文本。
    """
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def digest(value) -> str:
    """
    计算规范 JSON 的 SHA-256。

    @param value 参与摘要的协议值。
    @return 十六进制摘要。
    """
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def conservative_units(text: str) -> int:
    """
    以 UTF-8 字节计量硬预算，不假设供应商 tokenizer 实现。

    @param text 最终序列化文本。
    @return UTF-8 字节数。
    """
    return len(text.encode())


def estimate_tokens(text: str) -> int:
    """
    估算展示 token 数，不用于硬预算。

    @param text 待计量文本。
    @return CJK 字符数加其余字节数除以四向上取整。
    """
    return sum(len(m[0]) for m in CJK.finditer(text)) + (len(CJK.sub("", text).encode()) + 3) // 4


def clip_bytes(text: str, limit: int) -> str:
    """
    缩短非结构化字段，保留合法 UTF-8 字符边界。

    @param text 原文。
    @param limit 最大字节数。
    @return 截断或未改变的文本。
    """
    return text.encode()[:limit].decode(errors="ignore")


def normalize_text(text: str) -> str:
    """
    统一 Unicode 组合形式，折叠空白及大小写用于匹配。

    @param text 待比较原文。
    @return 规范化文本。
    """
    return " ".join(unicodedata.normalize("NFKC", text.casefold()).split())


def atomic_write(path: Path, data: bytes) -> None:
    """
    以同目录、0600 的临时文件原子替换目标；失败保留旧内容。

    @param path 已验证的目的路径。
    @param data 完整新内容。
    @return 无。
    @throws OSError 无法保存或替换时传递底层错误给领域调用方。
    """
    fd, name = tempfile.mkstemp(prefix=".emem-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(data)
            target.flush()
            os.fsync(target.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
