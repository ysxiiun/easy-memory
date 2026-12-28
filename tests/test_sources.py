"""
对真实生产读取器使用合成 T3 投影，验证活动 WAL 与来源分类。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from easy_memory.errors import EmemError
from easy_memory.sources.t3_sqlite import T3SQLiteAdapter
from tests.support import AT, IsolatedTest, file_stamp


class SourcesTest(IsolatedTest):

    """
    验证许可投影、跨环境隔离及安全降级。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def test_real_wal_snapshot_neither_writes_nor_misses_committed_data(self):
        """
        在 macOS 强制执行真实受保护读取，并测主库和 WAL 元数据不变。

        @return 无。
        """
        w = self.ws
        config, _ = self.memory()
        fixture = self.source(wal=True)
        fixture.con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        fixture.thread(text="提交在活动 WAL 中的发布规则")
        if sys.platform != "darwin":
            self.assertEqual(T3SQLiteAdapter(config).check().error, "E_SOURCE_DEFERRED")
            return
        wal = Path(str(w.source) + "-wal")
        with closing(sqlite3.connect(w.source, isolation_level=None)) as anchor:
            anchor.execute("BEGIN")
            self.assertEqual(anchor.execute("SELECT count(*) FROM orchestration_v2_projection_messages").fetchone()[0], 2)
            before = [file_stamp(p) for p in (w.source, wal)]
            adapter = T3SQLiteAdapter(config)
            project = adapter.discover()[0]
            snapshot = adapter.read_thread(project, "thread-01")
            self.assertEqual(adapter.check().mode, "sandbox")
            self.assertEqual([m.text for m in snapshot.messages], ["提交在活动 WAL 中的发布规则", "已收到。"])
            self.assertGreater(before[1][1], 0)
            self.assertEqual([file_stamp(p) for p in (w.source, wal)], before)
        with patch("easy_memory.sources.t3_reader.SANDBOX", w.root / "sandbox-unavailable"):
            self.assertEqual(T3SQLiteAdapter(config).check().error, "E_SOURCE_DEFERRED")

    def test_missing_schema_column_and_corrupt_json_are_diagnostic(self):
        """
        验证缺字段、损坏 JSON 和缺文件给出稳定诊断而不是源正文。

        @return 无。
        """
        self.ws.call("init")
        config = self.ws.configure()
        adapter = T3SQLiteAdapter(config)
        self.assertEqual(adapter.check().error, "E_SOURCE_UNAVAILABLE")
        fixture = self.source()
        fixture.thread()
        fixture.con.execute("UPDATE orchestration_v2_projection_messages SET payload_json='{' WHERE role='user'")
        with self.assertRaises(EmemError) as exc:
            adapter.read_thread(adapter.discover()[0], "thread-01")
        self.assertEqual(exc.exception.code, "E_SOURCE_SCHEMA")
        fixture.con.execute("ALTER TABLE orchestration_v2_projection_messages RENAME COLUMN streaming TO incomplete")
        diagnostic = adapter.check()
        self.assertEqual(diagnostic.error, "E_SOURCE_SCHEMA")
        self.assertEqual(diagnostic.missing, ("orchestration_v2_projection_messages.streaming",))

    def test_main_threads_and_filtered_messages(self):
        """
        独立验证三类主线程、子线程双条件、跨机与非真人消息。

        @return 无。
        """
        config, _ = self.memory()
        fixture = self.source()
        for provider in ("agy", "codex", "qoder"):
            run = fixture.thread(provider, provider=provider)
            fixture.message(provider + ":append", provider, run, AT - 1, "第二条真人输入")
            fixture.message(provider + ":fake", provider, run, AT - 1, "噪音", author="agent")
            fixture.message(provider + ":timer", provider, run, AT - 1, "噪音", flags={"scheduledTaskId": "tick"})
            fixture.message(provider + ":linked", provider, run, AT - 1, "噪音", flags={"linkedSender": {"peer": "test"}})
            fixture.message(provider + ":stream", provider, run, AT - 1, "噪音", streaming=1)
            fixture.message(provider + ":yfinal", provider, run, AT + 1, "最终答复", role="assistant",
                            flags={"delegatedCompletion": {"completed": True}})
            fixture.message(provider + ":zprogress", provider, run, AT + 2, "噪音", role="assistant", flags={"progress": True})
        exclusions = {
            "thread:import:remote": ({}, "remote_import"),
            "linked": ({"linkOrigin": {"peer": "sample"}}, "linked_origin"),
            "handoff": ({"handoff": {"peer": "sample"}}, "cross_environment_handoff"),
            "lineage-child": ({"lineage": {"relationshipToParent": "subagent"}}, "subagent_lineage"),
            "table-child": ({}, "subagent_table"),
            "thread:delegated-task:child": ({}, "delegated_thread"),
            "fork": ({"lineage": {"relationshipToParent": "fork"}}, "fork_history_unresolved"),
        }
        for key, (flags, _) in exclusions.items():
            fixture.thread(key, flags=flags)
        fixture.con.execute("INSERT INTO orchestration_v2_projection_subagents VALUES('table-child','codex','completed')")
        fixture.con.execute("INSERT INTO peer_environment_links VALUES('fixture-project','https://example.invalid')")
        adapter = T3SQLiteAdapter(config)
        project = adapter.discover()[0]
        for key, (_, reason) in exclusions.items():
            snapshot = adapter.read_thread(project, key)
            self.assertEqual(snapshot.excluded, reason, key)
            self.assertEqual(snapshot.messages, ())
        for provider in ("agy", "codex", "qoder"):
            snapshot = adapter.read_thread(project, provider)
            self.assertEqual([m.role for m in snapshot.messages], ["user", "user", "assistant"])
            self.assertEqual([m.text for m in snapshot.messages][1:], ["第二条真人输入", "最终答复"])
            self.assertTrue(all(m.provider == provider for m in snapshot.messages))

    def test_projected_message_text_must_be_a_json_string(self):
        """
        SQLite 查询拒绝非字符串正文，保留同轮的合法文本和最终答复。

        @return 无。
        """
        config, _ = self.memory()
        fixture = self.source()
        thread = "typed"
        run = fixture.thread(thread, text="必须保留合法真人正文")
        for i, text in enumerate(({"nested": {"toolOutput": "不应读取的内容"}}, ["不应读取的数组"], 17, True, None)):
            fixture.message(f"shape:{i}", thread, run, AT - 1, text)
        fixture.message("shape:assistant", thread, run, AT + 1, {"toolOutput": "不应取代合法答复"}, role="assistant")
        fixture.message("typed:user2", thread, run, AT - 1, "另一段正文")
        fixture.message("shape:tool", thread, run, AT - 1, "工具消息不合格", flags={"toolOutput": {"nested": "不应投影"}})
        adapter = T3SQLiteAdapter(config)
        seen = adapter.read_thread(adapter.discover()[0], thread)
        self.assertEqual([(m.message_id, m.text) for m in seen.messages],
                         [("typed:user", "必须保留合法真人正文"), ("typed:user2", "另一段正文"), ("typed:reply", "已收到。")])

    def test_workspace_scope_does_not_follow_outside_link(self):
        """
        带合法绝对路径的源仍需命中解析后的本机范围及黑名单。

        @return 无。
        """
        w = self.ws
        config, _ = self.memory(source={"local_roots": [str(w.project)], "ignore_projects": ["name:隐藏工程"]})
        fixture = self.source()
        link = w.project / "outside"
        link.symlink_to(w.user, target_is_directory=True)
        fixture.add_project("linked-root", link)
        fixture.add_project("missing", w.project / "missing")
        fixture.add_project("remote", "https://example.invalid/workspace")
        fixture.add_project("ignore", w.project, name="隐藏工程")
        actual = {x.external_id: x.excluded for x in T3SQLiteAdapter(config).discover()}
        self.assertEqual(actual, {"fixture-project": None, "ignore": "ignored_project", "linked-root": "nonlocal_workspace",
                                  "missing": "nonlocal_workspace", "remote": "nonlocal_workspace"})
