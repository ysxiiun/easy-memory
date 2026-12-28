"""
测试四类 Markdown 字节稳定、过期清理与单文件原子写入。

@since 2026-12-28
@author Easy Coding With Qoder
"""

from pathlib import Path
from unittest.mock import patch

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

    def test_l0_with_zero_two_five_and_six_projects(self):
        """
        项目数场景、超长项目名和 Markdown 清理都在同一真实渲染器验证。

        @return 无。
        """
        cfg, con = self.memory()
        w = self.ws
        radar = w.home / "rules/L0.md"
        project_indices = w.home / "views/projects"
        render_all(con, cfg, AT)
        self.assertNotIn("近7天", radar.read_text())
        for i in range(6):
            path = w.project / str(i)
            path.mkdir()
            with transaction(con):
                pid = register_project(con, ProjectRef("manual", f"fixture-{i}", f"工程{i} <img> [长名] " + "超" * 100, path))
                p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
                add_fact(con, cfg, p, Kind.RULE, "在视图中测试 ![图](https://example.invalid) <img>" , AT + i)
            if i not in (1, 4, 5):
                continue
            render_all(con, cfg, AT + 20)
            text = radar.read_text()
            line = [x for x in text.splitlines() if x.startswith("近7天：")]
            self.assertEqual(len(line), 1)
            self.assertEqual(len(line[0].split("、")), min(i + 1, 5))
            self.assertNotIn("<img>", text)
            self.assertNotIn("在视图中测试", text)
            self.assertLessEqual(len(radar.read_bytes()), 256)
        self.assertNotIn("工程0", radar.read_text())
        for view in project_indices.glob("*/INDEX.md"):
            body = view.read_text()
            self.assertIn("## 规范来源", body)
            self.assertNotIn("<img>", body)
            self.assertNotIn("![图]", body)
        before = w.snapshot()
        self.assertEqual(render_all(con, cfg, AT + 20)["written"], 0)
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
