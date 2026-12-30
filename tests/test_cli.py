"""
用真实 CLI 验证参数、退出码、工作流恢复及防静默停记。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import secrets
import time
from unittest.mock import patch

from easy_memory.budget import BudgetManager
from easy_memory.database import transaction
from easy_memory.diagnostics import doctor, record_heartbeat, status
from easy_memory.facts import add_fact, register_project
from easy_memory.models import Kind, ProjectRef
from easy_memory.search import list_projects, recent, search
from easy_memory.util import canonical_json, now_ms
from tests.fixtures.http_stub import HTTPStub
from tests.support import AT, IsolatedTest
from tests.test_budget import job


class CliTest(IsolatedTest):

    """
    公共和退出契约、阶段失败恢复以及轻量健康检查。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def test_v031_ac01_release_preserves_schema_and_defaults(self):
        """
        核对 CLI 版本、初始化迁移数、默认 provider 和既有 L0 体积。

        @return 无。
        """
        w = self.ws
        self.assertEqual(w.call("--version", as_json=False)[1], b"emem 0.3.2\n")
        cfg, _ = self.memory()
        self.assertEqual(cfg.distill["provider"], "rule_only")
        self.assertEqual(w.call("status")[0]["schema_version"], 3)
        self.assertEqual(w.query("SELECT version FROM schema_migrations ORDER BY version"), [(1,), (2,), (3,)])
        self.assertEqual(len((w.home / "rules/L0.md").read_bytes()), 576)

    def test_v031_ac21_real_sync_loops_advance_without_completing_early(self):
        """
        使用真实同步、来源、蒸馏和整理，在事务边界跳时模拟十五分钟积压。

        @return 无。
        """
        from easy_memory.cli import build_parser, dispatch
        from easy_memory.compact import _process
        from easy_memory.diagnostics import read_heartbeat
        from easy_memory.distill import execute_job
        from easy_memory.scan import scan

        w = self.ws
        cfg, con = self.memory()
        source = self.source()
        for i in range(9):
            source.thread(f"sync-fixture-{i}", text=f"必须复核 syncFixture{i}。")
        started = AT + 1_400_000
        scan(con, cfg, started - 2)
        scan(con, cfg, started - 1)
        completed = started - 590_000
        record_heartbeat(cfg, sync_at=completed)
        tick = [started]
        checks = []
        parser = build_parser()

        def check(write_con):
            """
            用当前时间查询所有轻量入口并验证没有提前写整轮完成。

            @param write_con 同步正在使用的写连接。
            @return 无。
            """
            self.assertFalse(write_con.in_transaction)
            marker = read_heartbeat(cfg)
            self.assertEqual(marker["last_sync_at"], completed)
            for argv in (["brief"], ["projects"], ["search", "复核"], ["recent"]):
                self.assertNotIn("health_warning", dispatch(parser.parse_args(argv), w.home, tick[0]))
            health = dispatch(parser.parse_args(["status"]), w.home, tick[0])["sync"]
            self.assertEqual(health["state"], "healthy")
            self.assertIn("last_progress_at", health)
            checks.append(marker["sync_progress_at"])

        def execute(write_con, config, current, adapter, external_allowed, budget, clock, stats, reasons, filtered_reasons):
            """
            在真实蒸馏任务前观察上次回调，完成后模拟任务耗时。

            @param write_con 实际命令连接。
            @param config 当前配置。
            @param current 待蒸馏任务。
            @param adapter 隔离来源适配器。
            @param external_allowed 当前是否允许外发。
            @param budget 独立账本。
            @param clock 原生产时钟，测试用假时钟替换。
            @param stats 任务统计。
            @param reasons 任务原因计数。
            @param filtered_reasons 模型过滤计数，本地路径为空。
            @return 当前授权是否保持。
            """
            check(write_con)
            result = execute_job(write_con, config, current, adapter, external_allowed, budget, lambda: tick[0], stats,
                                 reasons, filtered_reasons)
            tick[0] += 90_000
            return result

        def process(write_con, config, item, projects, trigger, budget, adapter, clock, external_allowed, detail):
            """
            在真实整理处理完作用域后推进时钟，下一作用域观察真实回调。

            @param write_con 实际命令连接。
            @param config 当前配置。
            @param item 整理作用域。
            @param projects 全局当前项目。
            @param trigger 触发原因。
            @param budget 独立账本。
            @param adapter 来源适配器。
            @param clock 原生产时钟，测试用假时钟替换。
            @param external_allowed 当前是否允许外发。
            @param detail 当前作用域明细。
            @return 无。
            """
            check(write_con)
            _process(write_con, config, item, projects, trigger, budget, adapter,
                     lambda: tick[0], external_allowed, detail)
            tick[0] += 45_000

        with patch("easy_memory.cli.now_ms", side_effect=lambda: tick[0]), \
                patch("easy_memory.distill.execute_job", side_effect=execute), \
                patch("easy_memory.compact._process", side_effect=process):
            result = dispatch(parser.parse_args(["sync"]), w.home, started)
        self.assertEqual((result["distill"]["done"], result["compact"]["refreshed"]), (9, 2))
        self.assertEqual(tick[0] - started, 900_000)
        self.assertEqual(checks, [started + 90_000 * i for i in range(10)] + [started + 855_000])
        self.assertEqual(read_heartbeat(cfg), {"last_scan_at": started, "last_sync_at": tick[0]})

    def test_v031_ac22_stalled_progress_strict_boundary_and_no_independent_renewal(self):
        """
        持锁不续命，独立命令及预演不改同步时间，错误和熔断仍可见。

        @return 无。
        """
        from easy_memory.cli import build_parser, dispatch
        from easy_memory.diagnostics import _sync_health, read_heartbeat
        from easy_memory.locking import writer_lock

        w = self.ws
        cfg, con = self.memory()
        self.source()
        progress = AT + 600_000
        record_heartbeat(cfg, sync_at=AT, sync_error="E_SOURCE_DEFERRED")
        record_heartbeat(cfg, progress_at=progress)
        parser = build_parser()
        for argv in (["scan"], ["distill"], ["compact"], ["scan", "--dry-run"],
                     ["distill", "--dry-run"], ["compact", "--dry-run", "--force"]):
            dispatch(parser.parse_args(argv), w.home, progress + 1)
            marker = read_heartbeat(cfg)
            self.assertEqual((marker["last_sync_at"], marker["sync_progress_at"], marker["sync_error"]),
                             (AT, progress, "E_SOURCE_DEFERRED"))
        with writer_lock(w.home):
            self.assertEqual(dispatch(parser.parse_args(["brief"]), w.home, progress + 600_000)["health_warning"]["code"], "degraded")
            self.assertEqual(dispatch(parser.parse_args(["brief"]), w.home, progress + 600_001)["health_warning"]["code"], "stale")
        self.assertEqual(_sync_health({"sync_progress_at": progress}, cfg, progress, {"open": False})["state"], "never_synced")
        self.assertEqual(_sync_health({"sync_progress_at": progress}, cfg, progress + 600_001, {"open": False})["state"], "stale")
        for bad in (True, -1, progress + 1, str(progress), AT - 1):
            health = _sync_health({"last_sync_at": AT, "sync_progress_at": bad}, cfg, progress, {"open": True})
            self.assertEqual((health["state"], health["age_seconds"]), ("degraded", 600))
            self.assertNotIn("last_progress_at", health)

    def test_help_validation_and_uninitialized_commands_never_create_home(self):
        """
        枚举 19 个实际命令帮助并检查未初始化、错误参数和 stderr。

        @return 无。
        """
        w = self.ws
        commands = ("init", "scan", "distill", "compact", "render", "sync", "brief", "projects", "recent", "search",
                    "timeline", "show", "add", "correct", "forget", "status", "budget", "doctor", "install-launchd")
        help_out = w.call("--help", as_json=False)[1].decode()
        self.assertIn("{" + ",".join(commands) + "}", help_out)
        for command in commands:
            self.assertIn("usage: emem", w.call(command, "--help", as_json=False)[1].decode())
        self.assertIn(b"emem 0.3.2", w.call("--version", as_json=False)[1])
        for command in ("brief", "compact", "projects", "recent", "status", "doctor", "budget", "render", "install-launchd"):
            self.assertEqual(w.call(command, expected=3)[0]["error"]["code"], "E_NOT_INITIALIZED")
        sentinel = secrets.token_hex(14)
        for args in (("search", "发布", "-k", "21"), ("sync", "--limit", "0"), ("distill", "--limit", "1001"),
                     ("projects", "--limit", "0"), ("recent", "--limit", "21"), ("recent", "-k", "0"),
                     ("timeline", "f_fixture", "--around", "-1"), ("show", "f_fixture", "--evidence-page", "0"),
                     ("search", "发布", "--project", "global", "--cwd", str(w.project)),
                     ("recent", "--project", "global", "--cwd", str(w.project)),
                     ("brief", "--global", "--project", "global"),
                     ("compact", "--global", "--cwd", str(w.project)),
                     ("brief", "--force"), ("brief", "--dry-run"),
                     ("add", "测试", "--global", "--project", "p_fixture"), ("not-a-command-" + sentinel,)):
            result, raw = w.call(*args, expected=2)
            self.assertEqual(result["error"]["code"], "E_USAGE")
            self.assertNotIn(sentinel.encode(), raw)
        self.assertFalse(w.home.exists())
        self.assertFalse((w.user / "Library").exists())

    def test_manual_commands_json_flags_and_exit_codes(self):
        """
        写入、纠正和遗忘可由机器调用，检索空列表不报错。

        @return 无。
        """
        w = self.ws
        w.call("init")
        w.configure()
        explicit = ("--cwd", str(w.project))
        first = w.call("add", "发布必须校验原记录", "--kind", "rule", *explicit)[0]["public_id"]
        found, raw = w.call("search", "发布", "--since", "7d", "--kind", "rule", *explicit)
        self.assertLessEqual(len(raw), 8000)
        self.assertEqual(found["items"][0]["public_id"], first)
        self.assertEqual(found["health_warning"]["code"], "never_synced")
        detail, raw = w.call("show", first)
        self.assertLessEqual(len(raw), 16000)
        self.assertEqual(detail["evidence"][0]["source"], "manual")
        second = w.call("correct", first, "发布必须校验完整记录")[0]["new_id"]
        self.assertEqual(w.call("correct", first, "再校验", expected=7)[0]["error"]["code"], "E_CONFLICT")
        self.assertEqual(w.call("timeline", second, "--around", "0")[0]["anchor"]["public_id"], second)
        self.assertEqual(w.call("forget", second)[0]["forgotten_versions"], 2)
        self.assertEqual(w.call("show", first, expected=6)[0]["error"]["code"], "E_NOT_FOUND")
        self.assertEqual(w.call("search", "发布", *explicit)[0]["items"], [])
        self.assertEqual(w.call("search", "发布", "--since", "2026-01-01T12:30", expected=2)[0]["error"]["code"], "E_USAGE")
        self.assertEqual(w.call("search", "发布", "--since", "2026-01-01")[0]["items"], [])

    def test_projects_and_recent_scope_filter_time_and_read_only(self):
        """
        通过真实 CLI 核验总览聚合、时间与显式作用域，不修改库或心跳。

        @return 无。
        """
        w = self.ws
        cfg, con = self.memory(general={"timezone": "Asia/Shanghai"}, source={"ignore_projects": ["id:blocked"]})
        with transaction(con):
            scopes = {}
            for label, name, root in (("new", "近期工程", w.project), ("old", "较早工程", None),
                                      ("empty", "尚无事实", None), ("blocked", "排除工程", None)):
                pid = register_project(con, ProjectRef("manual", label, name, root))
                scopes[label] = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            add_fact(con, cfg, scopes["old"], Kind.DECISION, "旧版沿用同步写入。", AT)
            add_fact(con, cfg, scopes["new"], Kind.RULE, "每次发布保留校验记录。", AT + 1000)
            newest = add_fact(con, cfg, scopes["new"], Kind.DECISION, "新版改用分区写入。", AT + 2000)["public_id"]
            add_fact(con, cfg, scopes["blocked"], Kind.DECISION, "排除项目的决策。", AT + 3000)
            add_fact(con, cfg, scopes["new"], Kind.NOTE, "过期条目。", AT + 4000, AT + 5000)
        record_heartbeat(cfg, sync_at=now_ms())
        before = w.snapshot()
        output = w.call("projects")[0]
        self.assertNotIn("health_warning", output)
        self.assertEqual(output["items"], [
            {"project": scopes["new"]["project_key"], "project_name": "近期工程", "active_facts": 2,
             "latest_time": "2026-01-01T08:00:02.000+08:00", "kinds": {"decision": 1, "rule": 1}},
            {"project": scopes["old"]["project_key"], "project_name": "较早工程", "active_facts": 1,
             "latest_time": "2026-01-01T08:00:00.000+08:00", "kinds": {"decision": 1}},
        ])
        self.assertEqual(w.call("projects", "--limit", "1")[0]["items"], output["items"][:1])
        start = ("--since", "2026-01-01T08:00:01.500+08:00")
        all_items = w.call("projects", *start, "--all")[0]["items"]
        self.assertEqual(all_items[0], {**output["items"][0], "active_facts": 1, "kinds": {"decision": 1}})
        self.assertEqual({row["project_name"] for row in all_items[1:]}, {"global", "较早工程", "尚无事实"})
        for row in all_items[1:]:
            self.assertEqual((row["active_facts"], row["latest_time"], row["kinds"]), (0, None, {}))
        latest = w.call("recent")[0]
        self.assertEqual([r["project_name"] for r in latest["items"]], ["近期工程", "近期工程", "较早工程"])
        by_cwd = w.call("recent", "--cwd", str(w.project), "--kind", "decision", *start)[0]
        self.assertEqual(by_cwd, w.call("recent", "--project", scopes["new"]["project_key"], "--kind", "decision", "--limit", "1")[0])
        self.assertEqual(by_cwd["items"], [{"public_id": newest, "kind": "decision", "origin": "manual", "status": "active",
                                            "project": scopes["new"]["project_key"], "project_name": "近期工程",
                                            "summary": "新版改用分区写入。", "estimated_tokens": 9,
                                            "time": "2026-01-01T08:00:02.000+08:00"}])
        self.assertEqual(w.call("recent", "--project", scopes["blocked"]["project_key"], expected=6)[0]["error"]["code"],
                         "E_NOT_FOUND")
        self.assertEqual(w.call("recent", "--cwd", str(w.root), expected=6)[0]["error"]["code"], "E_NOT_FOUND")
        self.assertEqual(w.call("projects", "--since", "", expected=2)[0]["error"]["code"], "E_USAGE")
        self.assertNotIn("health_warning", latest)
        self.assertEqual(w.snapshot(), before)

    def test_explicit_cwd_never_falls_back_from_hidden_child_project(self):
        """
        目录先确定子项目归属；黑名单和禁用都不能把显式查询扩到父项目。

        @return 无。
        """
        w = self.ws
        cfg, con = self.memory()
        leaf = w.project / "src"
        leaf.mkdir()
        with transaction(con):
            projects = {}
            for key, name, root in (("parent", "父工程", w.root), ("child", "子工程", w.project)):
                pid = register_project(con, ProjectRef("manual", key, name, root))
                projects[key] = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            parent = add_fact(con, cfg, projects["parent"], Kind.RULE, "归档父事实", AT)["public_id"]
            child = add_fact(con, cfg, projects["child"], Kind.RULE, "归档子事实", AT + 1)["public_id"]
            global_scope = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
            elsewhere = add_fact(con, cfg, global_scope, Kind.RULE, "归档全局事实", AT + 2)["public_id"]
        record_heartbeat(cfg, sync_at=now_ms())
        commands = (("search", "归档"), ("recent",))
        directory = ("--cwd", str(leaf))
        explicit = ("--project", projects["child"]["project_key"])
        for args in commands:
            visible = w.call(*args, *directory)[0]
            self.assertEqual([item["public_id"] for item in visible["items"]], [child])
            self.assertEqual(visible, w.call(*args, *explicit)[0])
        for exclusion in ("blacklist", "disabled"):
            if exclusion == "blacklist":
                w.configure(source={"ignore_projects": ["id:child"]})
            else:
                w.configure()
                con.execute("UPDATE projects SET enabled=0 WHERE id=?", (projects["child"]["id"],))
            before = w.snapshot()
            for args in commands:
                with self.subTest(command=args[0], exclusion=exclusion):
                    by_project = w.call(*args, *explicit, expected=6)[0]
                    self.assertEqual(by_project["error"]["code"], "E_NOT_FOUND")
                    self.assertEqual(w.call(*args, *directory, expected=6)[0], by_project)
                    matched = w.call(*args, "--cwd", str(w.root))[0]["items"]
                    self.assertEqual([item["public_id"] for item in matched], [parent])
                    all_items = w.call(*args)[0]["items"]
                    self.assertCountEqual([item["public_id"] for item in all_items], [parent, elsewhere])
            self.assertEqual(w.snapshot(), before)

    def test_explicit_cwd_only_counts_visible_projects_at_deepest_root(self):
        """
        最深层同目录只对可见项目判重；隐藏全部不会回退，删除目录后仍按登记路径匹配。

        @return 无。
        """
        w = self.ws
        cfg, con = self.memory()
        child_dir = w.project / "module"
        child_dir.mkdir()
        facts = {}
        with transaction(con):
            for key, root in (("parent", w.project), ("child", child_dir), ("peer", child_dir)):
                pid = register_project(con, ProjectRef("manual", key, key, root))
                project = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
                facts[key] = add_fact(con, cfg, project, Kind.RULE, f"归档规则 {key}", AT)["public_id"]
        cases = (("两条可见", [], True, "E_AMBIGUOUS_PROJECT"),
                 ("同目录另一条排除", ["id:peer"], True, None),
                 ("同目录另一条禁用", [], False, None),
                 ("最深层全部不可见", ["id:child"], False, "E_NOT_FOUND"),
                 ("最深层目录已删除", [], False, None))
        for scenario, ignored, peer_enabled, error in cases:
            if scenario == "最深层目录已删除":
                child_dir.rmdir()
            w.configure(source={"ignore_projects": ignored})
            con.execute("UPDATE projects SET enabled=? WHERE external_id='peer'", (peer_enabled,))
            before = w.snapshot()
            for args in (("search", "归档"), ("recent",)):
                with self.subTest(command=args[0], scenario=scenario):
                    result, _ = w.call(*args, "--cwd", str(child_dir), expected=6 if error else 0)
                    if error:
                        self.assertEqual(result["error"]["code"], error)
                    else:
                        self.assertEqual([item["public_id"] for item in result["items"]], [facts["child"]])
            self.assertEqual(w.snapshot(), before)

    def test_explicit_cwd_matches_case_alias_of_deepest_project(self):
        """
        在真实大小写不敏感卷上按目录身份匹配子项目；不可见时不返回父项目。

        @return 无。
        """
        w = self.ws
        child_dir = w.project / "sub-module"
        leaf = child_dir / "src"
        leaf.mkdir(parents=True)
        alias = w.project / "SUB-MODULE" / leaf.name
        if not alias.exists() or not alias.samefile(leaf):
            self.skipTest("测试所在卷区分目录名大小写")
        cfg, con = self.memory()
        facts = {}
        with transaction(con):
            for key, root in (("parent", w.project), ("child", child_dir)):
                pid = register_project(con, ProjectRef("manual", key, key, root))
                project = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
                facts[key] = add_fact(con, cfg, project, Kind.RULE, f"归档规则 {key}", AT)["public_id"]
        cases = (("可见", [], True), ("排除", ["id:child"], True), ("禁用", [], False))
        for scenario, ignored, enabled in cases:
            w.configure(source={"ignore_projects": ignored})
            con.execute("UPDATE projects SET enabled=? WHERE external_id='child'", (enabled,))
            for args in (("search", "归档"), ("recent",)):
                with self.subTest(command=args[0], scenario=scenario):
                    parent, _ = w.call(*args, "--cwd", str(w.project))
                    self.assertEqual([item["public_id"] for item in parent["items"]], [facts["parent"]])
                    if ignored or not enabled:
                        result, _ = w.call(*args, "--cwd", str(alias), expected=6)
                        self.assertEqual(result["error"]["code"], "E_NOT_FOUND")
                    else:
                        result, _ = w.call(*args, "--cwd", str(alias))
                        self.assertEqual([item["public_id"] for item in result["items"]], [facts["child"]])

    def test_real_sync_source_render_failures_and_recovery(self):
        """
        来源故障仍返回分阶段结果；视图失败不撤销事实，随后可重建。

        @return 无。
        """
        w = self.ws
        w.call("init")
        w.configure()
        failed = w.call("sync", expected=4)[0]
        self.assertEqual(failed["error"]["code"], "E_SOURCE_UNAVAILABLE")
        self.assertEqual(failed["scan"]["deferred"], 1)
        self.assertEqual(failed["distill"]["selected"], 0)
        self.assertEqual(failed["compact"]["provider_calls"], 0)
        self.assertIn("rendered_revision", failed["render"])
        self.assertTrue(failed["degraded"])
        self.assertEqual(w.call("status")[0]["sync"]["error"], "E_SOURCE_UNAVAILABLE")
        for args in (("search", "发布"), ("projects",), ("recent",)):
            self.assertEqual(w.call(*args)[0]["health_warning"]["code"], "degraded")
        self.assertEqual(w.call("doctor")[0]["source"]["error"], "E_SOURCE_UNAVAILABLE")
        self.source().thread(at=time.time_ns() // 1_000_000 - 1_500_000)
        self.assertEqual(w.call("sync")[0]["scan"]["queued"], 0)
        target = w.home / "views/global/preferences.md"
        old = w.root / "prior-view.md"
        target.rename(old)
        target.symlink_to(old)
        failed = w.call("sync", expected=8)[0]
        self.assertEqual(failed["error"]["code"], "E_RENDER")
        self.assertEqual(failed["distill"]["facts_created"], 1)
        self.assertEqual(failed["render"]["error"], "E_RENDER")
        snapshot = w.call("status")[0]
        self.assertTrue(snapshot["views"]["pending"])
        self.assertEqual(snapshot["sync"]["error"], "E_RENDER")
        for args in (("search", "发布"), ("projects",), ("recent",)):
            self.assertEqual(w.call(*args)[0]["health_warning"]["code"], "degraded")
        target.unlink()
        old.rename(target)
        repaired = w.call("sync")[0]
        self.assertEqual(repaired["distill"]["facts_created"], 0)
        self.assertFalse(repaired["degraded"])
        self.assertEqual(w.call("status")[0]["sync"]["state"], "healthy")
        self.assertNotIn("health_warning", w.call("search", "发布")[0])
        self.assertFalse(w.call("status")[0]["views"]["pending"])

    def test_sync_source_failure_blocks_stage_two_external_but_keeps_local_progress(self):
        """
        所有输入本机有效但源库不可读，首个硬错误保留，Stage 2 只用本地规则。

        @return 无。
        """
        w = self.ws
        w.call("init")
        with HTTPStub() as server:
            w.configure(distill={"provider": "openai_compatible",
                                 "openai_compatible": {"model": "fixture", "base_url": server.base}})
            for i in range(5):
                w.call("add", f"本地规则第 {i} 条", "--kind", "rule", "--cwd", str(w.project))
            failed = w.call("sync", expected=4)[0]
            self.assertEqual(failed["error"]["code"], "E_SOURCE_UNAVAILABLE")
            self.assertEqual(failed["scan"]["deferred"], 1)
            self.assertEqual(failed["distill"]["provider_calls"], 0)
            self.assertEqual((failed["compact"]["refreshed"], failed["compact"]["provider_calls"]), (2, 0))
            self.assertEqual(failed["compact"]["reasons"], {"snapshot_changed": 2})
            self.assertEqual(failed["render"]["revision"], failed["render"]["rendered_revision"])
            self.assertEqual(w.query("SELECT count(*) FROM usage_ledger"), [(0,)])
            self.assertEqual(server.requests, [])
            self.assertEqual(w.call("status")[0]["sync"]["error"], "E_SOURCE_UNAVAILABLE")
            brief = w.call("brief", "--cwd", str(w.project))[0]
            self.assertEqual((brief["mode"], brief["health_warning"]["code"]), ("fallback", "degraded"))

    def test_previews_and_doctor_are_read_only_with_provider_selected(self):
        """
        独立比较状态和文件，确保预演与诊断无请求、账本或心跳副作用。

        @return 无。
        """
        w = self.ws
        w.call("init")
        fixture = self.source()
        at = now_ms() - 1_500_000
        fixture.thread(at=at)
        with HTTPStub() as server:
            w.configure(distill={"provider": "openai_compatible",
                                 "openai_compatible": {"model": "fixture", "base_url": server.base}}, budget={"daily_calls": 1})
            w.call("scan")
            self.assertEqual(w.call("scan")[0]["queued"], 1)
            before = w.snapshot()
            for args in (("scan", "--dry-run"), ("distill", "--dry-run"), ("budget",), ("status",), ("doctor",)):
                self.assertIsInstance(w.call(*args)[0], dict)
            self.assertEqual(w.snapshot(), before)
            self.assertEqual(server.requests, [])
            server.status = 503
            result = w.call("sync")[0]
            self.assertEqual(result["distill"]["reasons"], {"E_PROVIDER_HTTP": 1})
            self.assertEqual(result["distill"]["provider_calls"], 1)
            self.assertEqual(result["distill"]["facts_created"], 1)
            self.assertTrue(result["degraded"])
            self.assertEqual(w.call("status")[0]["sync"]["error"], "E_PROVIDER_HTTP")
            for args in (("search", "发布"), ("projects",), ("recent",)):
                self.assertEqual(w.call(*args)[0]["health_warning"]["code"], "degraded")
            fixture.thread("budget-blocked", at=at + 10, text="新版发布必须校验预算结果。")
            w.call("scan")
            result = w.call("sync")[0]
            self.assertTrue(result["degraded"])
            self.assertEqual(result["distill"]["reasons"], {"budget_exhausted": 1})
            self.assertEqual(w.call("status")[0]["sync"]["error"], "budget_exhausted")
            self.assertEqual(w.call("search", "发布")[0]["health_warning"]["code"], "degraded")
            self.assertEqual(len(server.requests), 1)

    def test_sync_preexisting_circuit_uses_only_healthy_distill_fallback(self):
        """
        历史归并调用熔断蒸馏首选；预演不写，真实同步只发备选，不制造全局降级或心跳错误。

        @return 无。
        """
        w = self.ws
        _, con = self.memory()
        at = now_ms()
        self.source().thread("sync-fallback", at=at - 1_500_000)
        with HTTPStub() as server:
            cfg = w.configure(distill={"provider": "openai_compatible", "openai_compatible": {
                "base_url": server.base, "distill_model": "A", "distill_fallback_model": "B", "compact_model": "C"}})
            ledger = BudgetManager(con, cfg)
            ended = at - 900_000
            with transaction(con):
                for i in range(3):
                    entry, why = ledger.reserve_compact(1, str(i) * 64, ended - 1, 10, 4, model="A")
                    self.assertIsNone(why)
                    ledger.settle_entry(entry, ended, None, "E_PROVIDER_TIMEOUT")
            w.call("scan")
            self.assertEqual(w.call("scan")[0]["queued"], 1)
            before = w.snapshot()
            self.assertEqual(w.call("distill", "--dry-run")[0]["estimated_provider_calls"], 1)
            self.assertEqual(w.snapshot(), before)
            self.assertEqual(server.requests, [])
            sync = w.call("sync")[0]
            self.assertFalse(sync["degraded"])
            self.assertEqual((sync["distill"]["done"], sync["distill"]["fallback"], sync["distill"]["provider_calls"],
                              sync["distill"]["reasons"]), (1, 0, 1, {}))
            self.assertEqual([request[3]["model"] for request in server.requests], ["B"])
            self.assertEqual(w.query("SELECT model FROM usage_ledger WHERE job_id IS NOT NULL"), [("B",)])
            result = w.call("status")[0]
            self.assertEqual((result["sync"]["state"], result["sync"]["error"], result["circuit"]["open"],
                              result["health_warning"]["code"]), ("healthy", None, False, "model_fallback"))
            self.assertEqual(result["model_fallbacks"], [{"stage": "distill", "provider": "openai_compatible",
                             "primary_model": "A", "fallback_model": "B", "error_code": "circuit_open",
                             "failed_at": ended, "retry_after": ended + 3_600_000}])

    def test_heartbeat_boundary_circuit_and_lightweight_queries(self):
        """
        验证两倍周期边界、失联、熔断及三种查询均不触发重型诊断。

        @return 无。
        """
        cfg, con = self.memory(distill={"provider": "openai_compatible", "openai_compatible": {"model": "fixture"}})
        self.source()
        self.assertEqual(status(con, cfg, AT)["sync"]["state"], "never_synced")
        queries = ((lambda t: search(con, cfg, "发布", t), 8000), (lambda t: list_projects(con, cfg, t), None),
                   (lambda t: recent(con, cfg, t), 12000))
        with patch("easy_memory.diagnostics.check_scheduler", side_effect=AssertionError("read must not probe")), \
             patch("easy_memory.diagnostics.check_source", side_effect=AssertionError("read must not read source")):
            for query, _ in queries:
                self.assertEqual(query(AT)["health_warning"]["code"], "never_synced")
            record_heartbeat(cfg, scan_at=AT, sync_at=AT)
            for query, _ in queries:
                self.assertNotIn("health_warning", query(AT + 600_000))
                self.assertEqual(query(AT + 600_001)["health_warning"]["code"], "stale")
            ledger = BudgetManager(con, cfg)
            with transaction(con):
                for i in range(3):
                    queued = job(con, i)
                    entry, reason = ledger.reserve(queued, AT + i, 10, 3, model="fixture")
                    self.assertIsNone(reason)
                    ledger.settle_entry(entry, AT + i + 1, None, "E_PROVIDER_HTTP")
            for query, limit in queries:
                output = query(AT + 4)
                self.assertEqual(output["health_warning"]["code"], "circuit_open")
                if limit is not None:
                    self.assertLessEqual(len((canonical_json(output) + "\n").encode()), limit)
        probe = lambda label: (True, 8)
        self.assertEqual(doctor(con, cfg, AT + 4, scheduler_probe=probe)["sync"]["state"], "degraded")
        self.assertEqual(status(con, cfg, AT + 4, scheduler_probe=probe)["scheduler"]["last_exit_code"], 8)
