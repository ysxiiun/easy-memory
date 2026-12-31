"""
测试四类 Markdown 字节稳定、过期清理与单文件原子写入。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import hashlib
from pathlib import Path
from unittest.mock import patch

from easy_memory.compact import compact
from easy_memory.database import transaction
from easy_memory.errors import EmemError
from easy_memory.facts import add_fact, register_project
from easy_memory.models import Kind, ProjectRef
from easy_memory.render import render_all
from tests.support import AT, IsolatedTest


class RenderTest(IsolatedTest):

    """
    使用实际文件验证视图安全、L0 范围与替换失败恢复。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def test_v031_ac19_theme_lines_escape_and_age_independently(self):
        """
        测试任意项目的纯文本主题、Markdown 转义及不随邻居续期的窗口。

        @return 无。
        """
        import json

        from easy_memory.compact import compact
        from easy_memory.util import DAY_MS

        cfg, con = self.memory()
        pid = register_project(con, ProjectRef("manual", "any-project-name", "任意工作区", self.ws.project))
        p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        for kind, text in ((Kind.NOTE, "【设备】主力电脑已完成系统升级。"),
                           (Kind.TASK, "报销：差旅费用仍待补交凭证。"),
                           (Kind.NOTE, "【体检】年度检查已预约 <img> [链接](https://example.invalid)。")):
            add_fact(con, cfg, p, kind, text, AT)
        compact(con, cfg, AT + 1, force=True, clock=lambda: AT + 1)
        render_all(con, cfg, AT + 1)
        project = self.ws.home / "views/projects" / p["project_key"] / "BRIEF.md"
        overall = self.ws.home / "views/global/BRIEF.md"
        rendered = overall.read_text()
        self.assertIn("## 个人长期画像与跨项目偏好", rendered)
        self.assertIn("\n  - 【报销】", rendered)
        self.assertIn("\n  - 【设备】", rendered)
        self.assertIn("\n  - 【体检】", rendered)
        self.assertIn("&lt;img&gt;", rendered)
        self.assertNotIn("[链接](", rendered)
        self.assertIn("\n- 【体检】", project.read_text())
        self.assertIn("\n- 【设备】", project.read_text())
        future = AT + 22 * DAY_MS
        add_fact(con, cfg, p, Kind.NOTE, "【设备】已更新到新系统。", future)
        compact(con, cfg, future, force=True, clock=lambda: future)
        render_all(con, cfg, future)
        for view in (project, overall):
            text = view.read_text()
            self.assertIn("【设备】已更新到新系统", text)
            self.assertIn("【报销】差旅费用仍待补交凭证", text)
            self.assertNotIn("【体检】", text)
        data = json.loads(self.ws.query("SELECT brief_json FROM briefs WHERE project_id=1")[0][0])
        self.assertEqual([row["project"] for row in data["workstreams"]], [p["project_key"]])

    def test_v031_b1_07_global_theme_prioritizes_pending_clauses_over_status(self):
        """
        全局先保留同主题的待办分句，余量足够才带现状；相邻主题仍独立过窗。

        @return 无。
        """
        import json

        from easy_memory.compact import compact
        from easy_memory.util import DAY_MS

        cfg, con = self.memory()
        pid = register_project(con, ProjectRef("manual", "multi-clause-task", "合成空间", self.ws.project))
        p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        status = "机票已核验"
        action = "仍需补交发票"
        for kind, text, at in ((Kind.NOTE, "【体检】年度检查已预约。", AT),
                               (Kind.TASK, f"【报销】{status}。{action}。", AT),
                               (Kind.TASK, "【报销】餐费仍需确认。", AT + 1)):
            add_fact(con, cfg, p, kind, text, at)

        at = AT + 22 * DAY_MS
        add_fact(con, cfg, p, Kind.NOTE, "【设备】切换至新系统。", at)
        compact(con, cfg, at, force=True, clock=lambda: at)
        views = {key: json.loads(text) for key, text in self.ws.query("SELECT project_id,brief_json FROM briefs")}
        self.assertIn(f"{status}。{action}。", views[pid]["open_items"])
        summary = views[1]["workstreams"][0]["summary"]
        self.assertEqual(summary, f"【设备】切换至新系统。\n【报销】餐费仍需确认；{action}；{status}。")

        # 让较新的状态恰好占用剩余预算，只有真正待办能完整装下。
        at += 1
        large_status = "【设备】" + "甲" * 376 + "。"
        add_fact(con, cfg, p, Kind.NOTE, large_status, at)
        compact(con, cfg, at, force=True, clock=lambda: at)
        summary = json.loads(self.ws.query("SELECT brief_json FROM briefs WHERE project_id=1")[0][0])["workstreams"][0]["summary"]
        self.assertLessEqual(len(summary.encode()), 1200)
        self.assertEqual(summary, f"{large_status}\n【报销】餐费仍需确认；{action}。")

    def test_v031_b0_10_global_theme_keeps_independent_open_items_under_budget(self):
        """
        全局保留同一主题所有能完整装下的未闭环事项，邻主题仍独立退场。

        @return 无。
        """
        import json

        from easy_memory.compact import compact
        from easy_memory.util import DAY_MS

        cfg, con = self.memory()
        pid = register_project(con, ProjectRef("manual", "parallel-tasks", "合成空间", self.ws.project))
        p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        long_item = "账单仍需确认，" + "账" * 377 + "。"
        for kind, text, at in ((Kind.NOTE, "【体检】年度检查已预约。", AT),
                               (Kind.TASK, "【报销】" + long_item, AT),
                               (Kind.TASK, "【报销】差旅费用仍待补交凭证。", AT + 1),
                               (Kind.TASK, "【报销】餐费仍需确认。", AT + 2),
                               (Kind.NOTE, "【设备】主力电脑启动复核。", AT + 3)):
            add_fact(con, cfg, p, kind, text, at)
        compact(con, cfg, AT + 5, force=True, clock=lambda: AT + 5)
        old = json.loads(self.ws.query("SELECT brief_json FROM briefs WHERE project_id=1")[0][0])
        self.assertIn("【体检】", old["workstreams"][0]["summary"])

        at = AT + 22 * DAY_MS
        add_fact(con, cfg, p, Kind.NOTE, "【设备】切换至新系统。", at)
        compact(con, cfg, at, force=True, clock=lambda: at)
        views = {pid: json.loads(body) for pid, body in self.ws.query("SELECT project_id,brief_json FROM briefs")}
        line = "【报销】餐费仍需确认；差旅费用仍待补交凭证。"
        self.assertIn(line[:-1], views[pid]["open_items"])
        self.assertIn(long_item, views[pid]["open_items"])
        summary = views[1]["workstreams"][0]["summary"]
        self.assertEqual(summary, "【设备】切换至新系统。\n" + line)
        self.assertLessEqual(len(summary.encode()), 1200)

    def test_static_l0_bytes_and_mtime_across_projects_and_dates(self):
        """
        L0 从空库到多项目、跨日期始终字节不变，其他视图仍正确转义。

        @return 无。
        """
        cfg, con = self.memory()
        w = self.ws
        l0 = w.home / "rules/L0.md"
        original, stamp = l0.read_bytes(), l0.stat().st_mtime_ns
        self.assertEqual(len(original), 576)
        self.assertEqual(hashlib.sha256(original).hexdigest(), "2e4de4e433eaae2b4e117e4851fa2619559139f9156f566e223b38a165ab6dbe")
        for i in range(6):
            path = w.project / str(i)
            path.mkdir()
            with transaction(con):
                pid = register_project(con, ProjectRef("manual", f"fixture-{i}", f"工程{i} <img> [长名] " + "超" * 100, path))
                p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
                add_fact(con, cfg, p, Kind.RULE, "在视图中测试 ![图](https://example.invalid) <img>", AT + i)
            self.assertEqual(render_all(con, cfg, AT + 20 + i * 86400000)["l0_units"], 576)
            self.assertEqual((l0.read_bytes(), l0.stat().st_mtime_ns), (original, stamp))
        for view in (w.home / "views/projects").glob("*/INDEX.md"):
            body = view.read_text()
            self.assertIn("## 规范来源", body)
            self.assertNotIn("<img>", body)
            self.assertNotIn("![图]", body)
        before = w.snapshot()
        self.assertEqual(render_all(con, cfg, AT + 20 + 5 * 86400000)["written"], 0)
        self.assertEqual(w.snapshot(), before)

    def test_expiry_prunes_managed_file_and_preserves_unknown_file(self):
        """
        自然日和全局视图移除到期事实，但不删除用户的其他文件。

        @return 无。
        """
        cfg, con = self.memory()
        directory = cfg.home / "views/daily"
        unmanaged = directory / "keep.md"
        unmanaged.write_text("保留")
        with transaction(con):
            project = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
            add_fact(con, cfg, project, Kind.PREFERENCE, "偏好可检查的输出", AT, AT + 29)
        render_all(con, cfg, AT + 28)
        self.assertTrue((directory / "2026-01-01.md").is_file())
        self.assertIn("偏好可检查的输出", (cfg.home / "views/global/preferences.md").read_text())
        result = render_all(con, cfg, AT + 29)
        self.assertEqual(result["removed"], 1)
        self.assertFalse((directory / "2026-01-01.md").exists())
        self.assertEqual(unmanaged.read_text(), "保留")
        self.assertNotIn("偏好可检查的输出", (cfg.home / "views/global/preferences.md").read_text())

    def test_atomic_replace_error_preserves_both_formal_briefs(self):
        """
        分别让项目及全局 BRIEF.md 替换失败，确认旧文件和提交后恢复的边界。

        @return 无。
        """
        import os

        cfg, con = self.memory()
        pid = register_project(con, ProjectRef("manual", "render-fixture", "原子渲染工程", self.ws.project))
        project = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        overall = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        add_fact(con, cfg, project, Kind.RULE, "原项目规范。", AT)
        add_fact(con, cfg, overall, Kind.PREFERENCE, "原全局偏好。", AT)
        compact(con, cfg, AT, force=True, clock=lambda: AT)
        render_all(con, cfg, AT)
        paths = (cfg.home / "views/global/BRIEF.md", cfg.home / "views/projects" / project["project_key"] / "BRIEF.md")
        real_replace = os.replace
        for i, (target, scope, kind) in enumerate(zip(paths, (overall, project), (Kind.PREFERENCE, Kind.RULE)), 1):
            with self.subTest(scope=scope["project_key"]):
                before = target.read_bytes(), target.stat().st_mtime_ns
                at = AT + i
                marker = f"原子替换后的正式内容 {i}。"
                add_fact(con, cfg, scope, kind, marker, at)
                compact(con, cfg, at, force=True, clock=lambda: at)
                persisted = self.ws.query("SELECT * FROM briefs ORDER BY project_id")

                def reject(source: Path, destination: Path) -> None:
                    """
                    阻断当前受管目标，其他文件仍走真实单文件替换。

                    @param source 生产写入的同目录临时文件。
                    @param destination 即将替换的目标。
                    @return 无。
                    @throws OSError 当前目标的合成替换故障。
                    """
                    if destination == target:
                        raise OSError("fixture replacement unavailable")
                    real_replace(source, destination)

                with patch("easy_memory.util.os.replace", side_effect=reject), self.assertRaises(EmemError) as failed:
                    render_all(con, cfg, at)
                self.assertEqual(failed.exception.code, "E_RENDER")
                self.assertEqual((target.read_bytes(), target.stat().st_mtime_ns), before)
                self.assertEqual(list(target.parent.glob(".emem-*")), [])
                self.assertEqual(self.ws.query("SELECT * FROM briefs ORDER BY project_id"), persisted)
                self.assertEqual(self.ws.query("SELECT revision=rendered FROM view_state"), [(0,)])
                self.assertGreaterEqual(render_all(con, cfg, at)["written"], 1)
                self.assertIn(marker, target.read_text())
                self.assertEqual(self.ws.query("SELECT revision=rendered FROM view_state"), [(1,)])
                modified = target.stat().st_mtime_ns
                self.assertEqual(render_all(con, cfg, at)["written"], 0)
                self.assertEqual(target.stat().st_mtime_ns, modified)

    def test_atomic_replace_error_preserves_old_derived_content(self):
        """
        模拟真实文件替换失败，确保原目标字节不变且后续可重建。

        @return 无。
        """
        cfg, con = self.memory()
        target = cfg.home / "views/global/preferences.md"
        before = target.read_bytes()
        with transaction(con):
            project = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
            add_fact(con, cfg, project, Kind.PREFERENCE, "偏好简短的验收结果", AT)
        import os

        real_replace = os.replace

        def reject_target(source: Path, destination: Path) -> None:
            """
            仅让目标视图的系统替换失败，其他原子保存使用原实现。

            @param source 同目录的临时文件。
            @param destination 受管文件。
            @return 无。
            @throws OSError 模拟指定目标替换不可用。
            """
            if destination == target:
                raise OSError("fixture replacement unavailable")
            real_replace(source, destination)

        with patch("easy_memory.util.os.replace", side_effect=reject_target), self.assertRaises(EmemError) as failed:
            render_all(con, cfg, AT)
        self.assertEqual(failed.exception.code, "E_RENDER")
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(list(target.parent.glob(".emem-*")), [])
        self.assertEqual(self.ws.query("SELECT count(*) FROM facts"), [(1,)])
        self.assertEqual(self.ws.query("SELECT revision=rendered FROM view_state"), [(0,)])
        self.assertEqual(render_all(con, cfg, AT)["written"], 1)
        self.assertIn("偏好简短的验收结果", target.read_text())
