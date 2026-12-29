"""
在仓库临时目录隔离人工操作、时钟、T3 投影和外部程序的测试设施。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).with_name("fixtures")
AT = 1_767_225_600_000


def t3_time(ms: int) -> str:
    """
    模拟投影中的 UTC 毫秒文本时间。

    @param ms Unix 毫秒。
    @return ISO 8601 文本。
    """
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def file_stamp(path: Path) -> tuple[str, int, int]:
    """
    独立比较源主文件和 WAL 的内容、大小与修改时间。

    @param path 只允许本次测试生成的文件。
    @return SHA-256、文件长度和纳秒 mtime。
    """
    stat = path.stat()
    return hashlib.sha256(path.read_bytes()).hexdigest(), stat.st_size, stat.st_mtime_ns


def _toml(value) -> str:
    """
    只为已知 fixture 值生成 TOML 字面量，不读用户配置。

    @param value 字典、列表、字符串或标量。
    @return TOML 值。
    """
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k} = {_toml(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(_toml, value)) + "]"
    return json.dumps(value, ensure_ascii=False)


class TemporaryWorkspace:

    """
    创建可清理的仓内私有环境；子进程环境不继承用户密钥和代理。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def __init__(self, root: Path):
        """
        绑定一块只属于当前测试的临时根。

        @param root 已由 TemporaryDirectory 分配的绝对路径。
        @return 无。
        """
        self.root = root
        self.home = root / "memory"
        self.user = root / "user"
        self.tmp = root / "tmp"
        self.project = root / "project"
        self.source = root / "source.sqlite"
        self.db = self.home / "db" / "memory.sqlite"
        for directory in (self.user, self.tmp, self.project):
            directory.mkdir(mode=0o700)
        self.env = {"HOME": str(self.user), "TMPDIR": str(self.tmp), "EASY_MEMORY_HOME": str(self.home),
                    "PYTHONPATH": str(ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1",
                    "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.defpath)), "TZ": "UTC"}

    def call(self, *args: str, expected: int = 0, as_json: bool = True, explicit_home: bool = True,
             env: dict | None = None):
        """
        运行真实应用模块，并验证结果和诊断位于正确管道。

        @param args 子命令及参数。
        @param expected 独立断言的进程退出码。
        @param as_json 是否请求 JSON。
        @param explicit_home 是否显式传入 Home。
        @param env 本次子进程环境覆盖，不用于继承本机环境。
        @return 解码结果和含末尾换行的原始字节。
        @throws AssertionError 子进程退出码或输出管道不符。
        """
        argv = [sys.executable, "-B", "-m", "easy_memory"]
        if explicit_home:
            argv += ["--home", str(self.home)]
        if as_json:
            argv.append("--json")
        proc = subprocess.run([*argv, *args], cwd=self.root, env={**self.env, **(env or {})},
                              capture_output=True, timeout=20, check=False)
        assert proc.returncode == expected, (args[0], proc.returncode, proc.stdout, proc.stderr)
        raw, other = (proc.stderr, proc.stdout) if expected else (proc.stdout, proc.stderr)
        assert not other, (args[0], other)
        return (json.loads(raw) if as_json else raw), raw

    def configure(self, **tables):
        """
        写入合成配置，对真实测试系统仅引用本次临时目录。

        @param tables 需要覆盖的配置表，source 和 general 会补齐隔离设置。
        @return 生产配置解析结果。
        """
        from easy_memory.config import load_config

        tables["general"] = {"timezone": "UTC", **tables.get("general", {})}
        tables["source"] = {"path": str(self.source), "local_roots": [str(self.root)], **tables.get("source", {})}
        content = "\n".join(f"[{section}]\n" + "\n".join(f"{k} = {_toml(v)}" for k, v in values.items())
                            for section, values in tables.items())
        (self.home / "config.toml").write_text(content + "\n", encoding="utf-8")
        return load_config(self.home)

    def query(self, sql: str, params=()) -> list[tuple]:
        """
        用只读 SQLite 连接读取独立验收预期。

        @param sql 由测试写死的查询。
        @param params 查询绑定参数。
        @return SQLite 元组结果。
        """
        with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as con:
            return con.execute(sql, params).fetchall()

    def snapshot(self) -> tuple:
        """
        比较预演前后的业务库、视图、配置与心跳，不依赖生产计数。

        @return SQL 转储及各受管文本的相对路径和内容。
        """
        with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as con:
            rows = tuple(con.iterdump())
        files = tuple((p.relative_to(self.home).as_posix(), p.read_bytes()) for p in sorted(self.home.rglob("*"))
                      if p.is_file() and p.suffix in {".toml", ".json", ".md", ".log"})
        return rows, files


class IsolatedTest(unittest.TestCase):

    """
    单测试临时 Home 和清理生命周期，默认不会初始化应用。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def setUp(self) -> None:
        """
        在 repo 内分配测试根，并显式覆盖进程内路径解析环境。

        @return 无。
        """
        root = self.enterContext(tempfile.TemporaryDirectory(prefix=".emem-test-", dir=ROOT))
        self.ws = TemporaryWorkspace(Path(root))
        self.enterContext(patch.dict(os.environ, {k: self.ws.env[k] for k in ("HOME", "TMPDIR", "EASY_MEMORY_HOME")}))

    def memory(self, **tables):
        """
        用真实 init 构造记忆库，然后返回生产配置和可用连接。

        @param tables 可选配置覆盖。
        @return 配置及测试结束后关闭的写连接。
        """
        from easy_memory.database import connect_write

        self.ws.call("init")
        config = self.ws.configure(**tables)
        return config, self.enterContext(closing(connect_write(config.db)))

    def source(self, *, wal: bool = False):
        """
        生成并最终关闭本次测试唯一 T3 fixture。

        @param wal 是否使用活动 WAL 工作模式。
        @return 可按需写入本地伪投影的 fixture。
        """
        fixture = T3Fixture(self.ws.source, self.ws.project, wal=wal)
        self.addCleanup(fixture.con.close)
        return fixture


class T3Fixture:

    """
    独立构造最小官方投影列，不使用生产 SQL 生成预期数据。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def __init__(self, path: Path, project: Path, *, wal: bool = False):
        """
        创建伪造 SQLite，并为活动 WAL 禁自动 checkpoint。

        @param path 本次临时来源库。
        @param project 本次本机项目根。
        @param wal 是否使用 WAL。
        @return 无。
        """
        self.con = sqlite3.connect(path, isolation_level=None)
        self.path = path
        self.con.executescript((FIXTURES / "t3_schema.sql").read_text(encoding="utf-8"))
        if wal:
            assert self.con.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
            self.con.execute("PRAGMA wal_autocheckpoint=0")
        self.add_project("fixture-project", project)

    def add_project(self, project_id: str, root: Path | str, name: str = "演示工程") -> None:
        """
        写入单个独立的伪项目投影。

        @param project_id 合成来源项目标识。
        @param root 本机路径或待验证的伪远端路径。
        @param name 合成项目名。
        @return 无。
        """
        self.con.execute("INSERT INTO projection_projects VALUES(?,?,?,NULL)", (project_id, str(root), name))

    def thread(self, key: str = "thread-01", *, at: int = AT, project: str = "fixture-project", flags=None,
               provider: str = "codex", status: str = "completed", text: str = "发布前必须保留检查记录") -> str:
        """
        添加单线程及其一轮伪真人输入和答复。

        @param key 合成线程 ID。
        @param at 线程最后活动时间，输入稍早。
        @param project 来源项目 ID。
        @param flags 可选线程 JSON 标记。
        @param provider 标记模拟 Agent 来源。
        @param status 模拟 run 状态。
        @param text 模拟真人正文。
        @return 已创建的 run ID。
        """
        self.con.execute("INSERT INTO orchestration_v2_projection_threads VALUES(?,?,?,NULL,?)",
                         (key, project, t3_time(at), json.dumps(flags or {})))
        return self.add_run(key, ordinal=1, at=at, provider=provider, status=status, text=text)

    def add_run(self, thread: str, *, ordinal: int, at: int, text: str, provider: str = "codex",
                status: str = "completed") -> str:
        """
        向现有线程添加独立的一轮输入与答复，不改线程元数据。

        @param thread 合成线程 ID。
        @param ordinal 该轮在同线程内的顺序。
        @param at 模拟的最后活动时间。
        @param text 合成真人正文。
        @param provider 模拟的 Agent 来源。
        @param status 模拟的 run 状态。
        @return 已创建的 run ID。
        """
        key = thread if ordinal == 1 else f"{thread}:{ordinal}"
        run_id = key + ":run"
        self.con.execute("INSERT INTO orchestration_v2_projection_runs VALUES(?,?,?,?,?,?,?)",
                         (run_id, thread, ordinal, provider, status, t3_time(at - 2), t3_time(at) if status == "completed" else None))
        self.message(key + ":user", thread, run_id, at - 2, text)
        self.message(key + ":reply", thread, run_id, at, "已收到。", role="assistant")
        return run_id

    def message(self, key, thread, run_id, at, text, *, role="user", author=None, streaming=0, flags=None):
        """
        写入单条消息投影，默认用户为真人，助手为 Provider 最终输出。

        @param key 合成消息 ID。
        @param thread 所属线程。
        @param run_id 所属 run。
        @param at 消息出现时间。
        @param text 供测试的合成正文。
        @param role 投影角色。
        @param author 可选 createdBy 溯源覆盖。
        @param streaming 模拟流式标记。
        @param flags 其余白名单和禁止字段的边界数据。
        @return 无。
        """
        payload = {"text": text, "createdBy": author or ("user" if role == "user" else "agent"), **(flags or {})}
        if role == "assistant":
            payload.setdefault("creationSource", "provider")
        self.con.execute("INSERT INTO orchestration_v2_projection_messages VALUES(?,?,?,?,?,?,?,?)",
                         (key, thread, run_id, role, streaming, t3_time(at), t3_time(at), json.dumps(payload, ensure_ascii=False)))

    def update_reply(self, key: str, *, at: int, text: str) -> None:
        """
        仅改动第一轮助手回复与线程更新时间，不改变任何真人消息。

        @param key 已存在的合成线程 ID。
        @param at 更新的 UTC 毫秒。
        @param text 新的合成助手回复。
        @return 无。
        """
        self.update(key, at=at)
        payload = json.dumps({"text": text, "createdBy": "agent", "creationSource": "provider"}, ensure_ascii=False)
        self.con.execute("UPDATE orchestration_v2_projection_messages SET payload_json=?,updated_at=? WHERE message_id=?",
                         (payload, t3_time(at), key + ":reply"))

    def update(self, key: str, *, at: int, text: str | None = None, deleted: bool = False) -> None:
        """
        模拟迟到更新、编辑或删除，并让独立的源时间可控。

        @param key 已存在的线程 ID。
        @param at 线程及可选消息新时间。
        @param text 可选的新真人正文。
        @param deleted 是否软删除线程。
        @return 无。
        """
        time = t3_time(at)
        self.con.execute("UPDATE orchestration_v2_projection_threads SET updated_at=?,deleted_at=? WHERE thread_id=?",
                         (time, time if deleted else None, key))
        if text is not None:
            self.con.execute("UPDATE orchestration_v2_projection_messages SET payload_json=?,updated_at=? WHERE message_id=?",
                             (json.dumps({"text": text, "createdBy": "user"}, ensure_ascii=False), time, key + ":user"))
