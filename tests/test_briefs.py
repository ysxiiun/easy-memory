"""
验证双层简报的只读契约、实时失效、受管文件与强治理。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
from unittest.mock import patch

from easy_memory.briefs import clip_section, project_projection
from easy_memory.budget import BudgetManager
from easy_memory.cli import build_parser, dispatch
from easy_memory.database import transaction
from easy_memory.diagnostics import record_heartbeat
from easy_memory.facts import add_fact, register_project
from easy_memory.models import Kind, ProjectRef
from easy_memory.render import render_all
from easy_memory.util import now_ms
from tests.fixtures.http_stub import HTTPStub
from tests.support import AT, IsolatedTest, file_stamp
from tests.test_budget import job
from tests.test_compact import candidate, completion, request_body, valid_response


class BriefTest(IsolatedTest):

    """
    以真实 CLI、SQLite 查询和两个独立受管文件验证用户可见结果。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def add(self, text, *, cwd=None, kind="rule"):
        """
        使用真实补录入口构造项目或显式全局事实。

        @param text 本次合成事实正文。
        @param cwd 指定项目目录；None 表示本例项目根。
        @param kind 任一合法事实类型。
        @return 事实公开标识。
        """
        return self.ws.call("add", text, "--kind", kind, "--cwd", str(cwd or self.ws.project))[0]["public_id"]

    def test_read_scope_and_lightweight_health_use_only_local_snapshots(self):
        """
        检查默认入口、显式作用域、四阶段健康和预演都不改业务库或视图。

        @return 无。
        """
        w = self.ws
        cfg, con = self.memory()
        self.assertEqual(w.call("brief")[0]["state"], "empty")
        manual = self.add("向简报登记一条规范")
        overview = w.call("brief")[0]
        key = overview["projects"][0]["project"]
        self.assertEqual((overview["scope"], overview["state"], overview["active_projects"], overview["active_facts"]),
                         ("global", "pending", 1, 0))
        expected_project = {"position", "architecture", "deliverables", "open_items"}
        local = w.call("compact", "--cwd", str(w.project), "--force")[0]
        self.assertEqual((local["scope"], local["refreshed"], local["provider_calls"]), ("project", 2, 0))
        project = w.call("brief", "--project", key)[0]
        self.assertEqual(project, w.call("brief", "--cwd", str(w.project))[0])
        self.assertEqual((project["state"], project["mode"], project["new_active"]), ("ready", "local", 0))
        self.assertEqual(set(project["brief"]), expected_project)
        self.assertNotIn("projects", project)
        overall = w.call("brief", "--global")[0]
        self.assertEqual(overall, w.call("brief", "--project", "global")[0])
        self.assertNotIn("projects", overall)
        self.assertEqual(overall["brief"]["workstreams"][0]["project_name"], project["project_name"])
        self.assertEqual(w.call("brief", "--project", "missing", expected=6)[0]["error"]["code"], "E_NOT_FOUND")
        self.assertEqual(w.call("show", manual)[0]["replaced_by"], None)
        sizes = w.query("SELECT project_id,length(CAST(brief_json AS BLOB)) FROM briefs ORDER BY project_id")
        self.assertLessEqual(sizes[0][1], 2304)
        self.assertLessEqual(sizes[1][1], 3072)

        with HTTPStub() as server:
            cfg = w.configure(distill={"provider": "openai_compatible",
                                      "openai_compatible": {"base_url": server.base, "model": "fixture-model"}})
            args = build_parser().parse_args(["brief"])
            now = now_ms()
            with patch("easy_memory.diagnostics.check_scheduler", side_effect=AssertionError("unexpected scheduler")), \
                    patch("easy_memory.diagnostics.check_source", side_effect=AssertionError("unexpected source")), \
                    patch("easy_memory.cli.writer_lock", side_effect=AssertionError("unexpected writer lock")), \
                    patch("easy_memory.compact.SOURCES", {}):
                self.assertEqual(dispatch(args, w.home, now)["health_warning"]["code"], "never_synced")
                record_heartbeat(cfg, sync_at=now - 600_000)
                self.assertNotIn("health_warning", dispatch(args, w.home, now))
                self.assertEqual(dispatch(args, w.home, now + 1)["health_warning"]["code"], "stale")
                record_heartbeat(cfg, sync_at=now, sync_error="E_SOURCE_DEFERRED")
                self.assertEqual(dispatch(args, w.home, now)["health_warning"]["code"], "degraded")
                manager = BudgetManager(con, cfg)
                for i in range(3):
                    jid = job(con, i + 1)
                    with transaction(con):
                        manager.reserve(jid, now, 10, 10)
                        manager.settle(jid, now, None, "E_PROVIDER_HTTP")
                record_heartbeat(cfg, sync_at=now)
                self.assertEqual(dispatch(args, w.home, now)["health_warning"]["code"], "circuit_open")
                snapshot = w.snapshot()
                preview = dispatch(build_parser().parse_args(["compact", "--force", "--dry-run"]), w.home, now)
                self.assertEqual((preview["estimated_provider_calls"], preview["provider_calls"], preview["refreshed"]), (0, 0, 0))
                dispatch(args, w.home, now)
                self.assertEqual(w.snapshot(), snapshot)
            self.assertEqual(server.requests, [])

    def test_r2_b1_03_local_brief_keeps_full_rule_and_projection_keeps_safe_boundaries(self):
        """
        本地正式简报保留完整 744B 规则，缩略也不能把许可版本改成被禁止的版本。

        @return 无。
        """
        w = self.ws
        _, con = self.memory()
        sentence = "规" * 231 + "。"
        constraint = "仅允许安装 v1.2.30，禁止安装 v1.2.3。"
        rule = sentence + constraint
        self.assertEqual(len(rule.encode()), 744)
        public_id = self.add(rule)
        compact = w.call("compact", "--force", "--cwd", str(w.project))[0]
        self.assertEqual(compact["provider_calls"], 0)
        brief = w.call("brief", "--cwd", str(w.project))[0]
        self.assertEqual((brief["mode"], brief["provider"], brief["limited"]), ("local", "rule_only", False))
        self.assertEqual(brief["brief"]["architecture"], rule)
        (stored, limited), = w.query("SELECT brief_json,limited FROM briefs WHERE project_id<>1")
        self.assertEqual((json.loads(stored), limited), (brief["brief"], 0))
        self.assertLessEqual(len(stored.encode()), 3072)
        view = w.home / "views/projects" / brief["project"] / "BRIEF.md"
        self.assertIn(rule, view.read_text(encoding="utf-8"))

        row = con.execute("SELECT * FROM facts WHERE public_id=?", (public_id,)).fetchone()
        for cap, expected in ((720, sentence), (180, "暂无可核实记录。")):
            with self.subTest(cap=cap):
                sections, clipped = project_projection([row], section_bytes=cap)
                result = sections["architecture"]
                self.assertTrue(clipped)
                self.assertEqual(result, expected)
                self.assertFalse(result.endswith("仅允许安装 v1.2.3"))
                self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), cap)

        limit = len("仅允许安装 v1.2.3".encode()) + 2
        self.assertEqual(clip_section(constraint, limit), "仅允许安装…")
        self.assertEqual(clip_section("检查 /opt/fixture/long-file.py 然后归档。", 25), "检查…")

    def test_r2_b1_03_project_budget_reserves_a_complete_fact_in_each_section(self):
        """
        四栏首条完整事实先入册，总预算放不下的后续事实不做局部拼接。

        @return 无。
        """
        w = self.ws
        self.memory()
        self.add("备选" + "录" * 231 + "。")
        expected = {}
        for section, kind, char in (("position", "note", "位"), ("architecture", "rule", "规"),
                                    ("deliverables", "incident", "交"), ("open_items", "task", "待")):
            expected[section] = char * 244 + "。"
            self.add(expected[section], kind=kind)

        w.call("compact", "--force", "--cwd", str(w.project))
        brief = w.call("brief", "--cwd", str(w.project))[0]
        self.assertEqual(brief["active_facts"], 5)
        self.assertTrue(brief["limited"])
        self.assertEqual(brief["brief"], expected)
        (stored,), = w.query("SELECT brief_json FROM briefs WHERE project_id<>1")
        self.assertLessEqual(len(stored.encode()), 3072)

    def test_immediate_exclusions_scope_disambiguation_and_pruning(self):
        """
        目录别名和黑名单即时改变可见性，文件只由 render 清理。

        @return 无。
        """
        w = self.ws
        cfg, con = self.memory()
        sub = w.project / "nested"
        sub.mkdir()
        alias = w.root / "alias"
        alias.symlink_to(sub, target_is_directory=True)
        parent = register_project(con, ProjectRef("manual", "parent-fixture", "同名工程", w.project))
        nested = register_project(con, ProjectRef("manual", "nested-fixture", "同名工程", sub))
        marker = "嵌套简报唯一标记"
        for pid, text in ((parent, "父工程规范"), (nested, marker)):
            p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            with transaction(con):
                add_fact(con, cfg, p, Kind.RULE, text, AT)
        keys = dict(w.query("SELECT id,project_key FROM projects"))
        self.assertEqual(w.call("brief", "--project", "同名工程", expected=6)[0]["error"]["code"], "E_AMBIGUOUS_PROJECT")
        self.assertEqual(w.call("brief", "--cwd", str(alias))[0]["project"], keys[nested])
        empty = register_project(con, ProjectRef("manual", "empty-fixture", "空项目", None))
        self.assertEqual(w.call("brief", "--project", "空项目")[0]["state"], "empty")
        self.assertEqual(w.call("compact", "--force", "--project", "空项目")[0]["provider_calls"], 0)
        self.assertNotIn(empty, [row[0] for row in w.query("SELECT project_id FROM briefs")])
        w.call("compact", "--force")
        nested_path = w.home / "views/projects" / keys[nested] / "BRIEF.md"
        overall = w.home / "views/global/BRIEF.md"
        unknown = nested_path.with_name("keep.md")
        unknown.write_text("不能删这份文件", encoding="utf-8")
        self.assertIn(marker, nested_path.read_text())
        self.assertIn(marker, overall.read_text())
        for pattern in ("id:nested-fixture", "nested-fixture", "path:" + str(alias)):
            with self.subTest(pattern=pattern):
                w.configure(source={"ignore_projects": [pattern]})
                hidden, raw = w.call("brief")
                self.assertEqual((hidden["state"], hidden["brief"], hidden["active_projects"]), ("pending", None, 1))
                self.assertNotIn(keys[nested].encode(), raw)
                self.assertNotIn(marker.encode(), raw)
                self.assertEqual(w.call("brief", "--cwd", str(alias), expected=6)[0]["error"]["code"], "E_NOT_FOUND")
                self.assertEqual(w.call("compact", "--project", keys[nested], "--dry-run", expected=6)[0]["error"]["code"], "E_NOT_FOUND")
                self.assertTrue(nested_path.is_file())
        self.assertGreaterEqual(w.call("render")[0]["removed"], 2)
        self.assertFalse(nested_path.exists())
        self.assertFalse(overall.exists())
        self.assertEqual(unknown.read_text(), "不能删这份文件")
        self.assertEqual(w.call("brief", "--project", "同名工程")[0]["project"], keys[parent])
        w.configure(source={"ignore_projects": ["name:同名工程"]})
        self.assertEqual(w.call("brief")[0]["active_projects"], 0)

    def test_correct_forget_clear_both_levels_and_next_provider_package(self):
        """
        纠偏和遗忘清除 SQLite 与双层视图，后续真实请求不能带回旧正文。

        @return 无。
        """
        w = self.ws
        w.call("init")
        w.configure()
        marker, corrected = "独立验收历史标记 oldSymbol", "独立验收新标记 newSymbol"
        first = self.add(marker)
        survivor = self.add("另一条独立有效事实 stableSymbol")
        w.call("compact", "--force")
        p, = w.call("brief")[0]["projects"]
        paths = (w.home / "views/projects" / p["project"] / "BRIEF.md", w.home / "views/global/BRIEF.md")
        for path in paths:
            self.assertIn(marker, path.read_text())
        fixed = w.call("correct", first, corrected)[0]
        second = fixed["new_id"]
        self.assertTrue(fixed["rendered"])
        self.assertEqual(w.call("show", first)[0]["version_chain"], [first, second])
        self.assertEqual(w.query("SELECT brief_json FROM briefs"), [(None,), (None,)])
        self.assertFalse(any(path.exists() for path in paths))
        w.call("compact", "--force")
        for path in paths:
            self.assertNotIn(marker, path.read_text())
            self.assertIn(corrected, path.read_text())
        forgotten = w.call("forget", first)[0]
        self.assertEqual((forgotten["forgotten_versions"], forgotten["rendered"]), (2, True))
        self.assertEqual(w.query("SELECT brief_json FROM briefs"), [(None,), (None,)])
        self.assertFalse(any(path.exists() for path in paths))
        self.assertEqual(w.query("SELECT body, status FROM facts WHERE public_id IN (?,?) ORDER BY id", (first, second)),
                         [("", "deleted"), ("", "deleted")])
        self.assertEqual(w.query("SELECT entity FROM fact_entities WHERE entity IN ('oldsymbol','newsymbol')"), [])
        self.assertEqual(w.query("SELECT project_id FROM briefs WHERE instr(brief_json,?)>0", (corrected,)), [])
        for args in ((), ("--cwd", str(w.project))):
            _, raw = w.call("brief", *args)
            self.assertNotIn(marker.encode(), raw)
            self.assertNotIn(corrected.encode(), raw)
        for table in ("facts_fts", "facts_cjk_fts"):
            self.assertEqual(w.query(f"SELECT count(*) FROM {table} WHERE rowid IN (SELECT id FROM facts WHERE public_id IN (?,?))",
                                     (first, second)), [(0,)])
        self.assertEqual(w.call("show", survivor)[0]["status"], "active")

        def summarize(payload):
            """
            模拟正式项目简报保留仍有效的代码实体，以便核对全局复用。

            @param payload 测试端点收到的项目或全局请求。
            @return 对应作用域的合成响应。
            """
            packet = request_body(payload)
            result = candidate(packet)
            if packet["scope"] == "project":
                result["brief"] = {**result["brief"], "deliverables": "已保留独立有效事实 stableSymbol"}
            return completion(result)

        with HTTPStub() as server:
            server.respond = summarize
            w.configure(distill={"provider": "openai_compatible",
                                 "openai_compatible": {"base_url": server.base, "model": "fixture-model"}})
            self.assertEqual(w.call("compact", "--force")[0]["provider_calls"], 2)
            for _, _, _, raw in server.requests:
                body = raw["messages"][1]["content"]
                self.assertIn("stableSymbol", body)
                self.assertNotIn(marker, body)
                self.assertNotIn(corrected, body)
                self.assertIsNone(json.loads(body)["previous_brief"])

    def test_gov_cleanup_failure_rolls_back_but_later_render_failure_is_committed(self):
        """
        强清理失败不动事实、不跟随链接，提交后的普通渲染失败可单独恢复。

        @return 无。
        """
        w = self.ws
        w.call("init")
        w.configure()
        first = self.add("待治理的保留正文")
        w.call("compact", "--force")
        project = w.call("brief")[0]["projects"][0]["project"]
        project_file = w.home / "views/projects" / project / "BRIEF.md"
        global_file = w.home / "views/global/BRIEF.md"
        raw = project_file.read_bytes()
        project_file.unlink()
        outside = w.root / "outside.txt"
        outside.write_text("隔离的链接目标", encoding="utf-8")
        stamp = file_stamp(outside)
        project_file.symlink_to(outside)
        for args in (("correct", first, "更新失败"), ("forget", first)):
            failed = w.call(*args, expected=8)[0]
            self.assertEqual(failed["error"]["code"], "E_RENDER")
            self.assertIs(failed["committed"], False)
            self.assertEqual(w.call("show", first)[0]["status"], "active")
            self.assertEqual(file_stamp(outside), stamp)
            self.assertIn("待治理的保留正文", global_file.read_text())
        project_file.unlink()
        project_file.write_bytes(raw)
        preferences = w.home / "views/global/preferences.md"
        preferences.unlink()
        preferences.symlink_to(outside)
        committed = w.call("forget", first, expected=8)[0]
        self.assertEqual(committed["error"]["code"], "E_RENDER")
        self.assertEqual((committed["committed"], committed["rendered"]), (True, False))
        self.assertFalse(project_file.exists())
        self.assertFalse(global_file.exists())
        self.assertEqual(file_stamp(outside), stamp)
        self.assertEqual(w.call("show", first, expected=6)[0]["error"]["code"], "E_NOT_FOUND")
        self.assertTrue(w.call("status")[0]["views"]["pending"])
        preferences.unlink()
        rendered = w.call("render")[0]
        self.assertEqual(rendered["revision"], rendered["rendered_revision"])

    def test_expiry_render_prunes_only_managed_briefs_and_never_reads_views(self):
        """
        过期事实让两级简报失效，磁盘手工更改不能回流简报。

        @return 无。
        """
        from easy_memory.compact import compact

        w = self.ws
        cfg, con = self.memory()
        pid = register_project(con, ProjectRef("manual", "expiring", "过期工程", w.project))
        p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        with transaction(con):
            add_fact(con, cfg, p, Kind.RULE, "短期规范", AT, AT + 100)
        compact(con, cfg, AT, force=True, clock=lambda: AT)
        render_all(con, cfg, AT)
        project = w.home / "views/projects" / p["project_key"] / "BRIEF.md"
        global_path = w.home / "views/global/BRIEF.md"
        project.write_text("独立的文件编辑", encoding="utf-8")
        unrelated = project.with_name("legacy.md")
        unrelated.write_text("自存文件", encoding="utf-8")
        args = build_parser().parse_args(["brief", "--project", p["project_key"]])
        self.assertIn("短期规范", json.dumps(dispatch(args, w.home, AT), ensure_ascii=False))
        self.assertEqual(dispatch(args, w.home, AT + 100)["state"], "empty")
        self.assertGreaterEqual(render_all(con, cfg, AT + 100)["removed"], 2)
        self.assertFalse(project.exists())
        self.assertFalse(global_path.exists())
        self.assertEqual(unrelated.read_text(), "自存文件")

    def test_long_names_and_many_projects_keep_whole_json_and_scope_counts(self):
        """
        序列化的引号、反斜杠和四字节字符均计入预算，明细截断不减少执行项目。

        @return 无。
        """
        w = self.ws
        cfg, con = self.memory()
        names = {}
        for i in range(60):
            path = w.project / str(i)
            path.mkdir()
            name = f"工程{i:02d}" + '"\\🚀' * 36
            with transaction(con):
                pid = register_project(con, ProjectRef("manual", f"length-project-{i}", name, path))
                p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
                names[p["project_key"]] = name
                add_fact(con, cfg, p, Kind.RULE, f"核心工作约定 {i} " + '"\\🚀' * 38, AT + i)
        preview, raw = w.call("compact", "--force", "--dry-run")
        self.assertLessEqual(len(raw), 16000)
        self.assertTrue(preview["truncated"])
        self.assertEqual((preview["due"], preview["selected"], preview["refreshed"]), (61, 61, 0))
        result, raw = w.call("compact", "--force")
        self.assertLessEqual(len(raw), 16000)
        self.assertEqual((result["refreshed"], result["provider_calls"]), (61, 0))
        brief, raw = w.call("brief")
        self.assertLessEqual(len(raw), 12000)
        self.assertTrue(brief["truncated"])
        self.assertEqual(brief["active_projects"], 60)
        for row in [*result["items"], *brief["projects"], *brief["brief"]["workstreams"]]:
            if row["project"] != "global":
                self.assertEqual(row["project_name"], names[row["project"]])
        self.assertEqual(len(brief["projects"]), 10)
