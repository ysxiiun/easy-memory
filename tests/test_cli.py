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
from easy_memory.search import search
from easy_memory.util import canonical_json
from tests.fixtures.http_stub import HTTPStub
from tests.support import AT, IsolatedTest
from tests.test_budget import job


class CliTest(IsolatedTest):

    """
    公共和退出契约、阶段失败恢复以及轻量健康检查。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def test_help_validation_and_uninitialized_commands_never_create_home(self):
        """
        枚举 15 个实际命令帮助并检查未初始化、错误参数和 stderr。

        @return 无。
        """
        w = self.ws
        commands = ("init", "scan", "distill", "render", "sync", "search", "timeline", "show", "add", "correct",
                    "forget", "status", "budget", "doctor", "install-launchd")
        help_out = w.call("--help", as_json=False)[1].decode()
        for command in commands:
            self.assertIn(command, help_out)
            self.assertIn("usage: emem", w.call(command, "--help", as_json=False)[1].decode())
        self.assertIn(b"emem 0.1.0", w.call("--version", as_json=False)[1])
        for command in ("status", "doctor", "budget", "render", "install-launchd"):
            self.assertEqual(w.call(command, expected=3)[0]["error"]["code"], "E_NOT_INITIALIZED")
        sentinel = secrets.token_hex(14)
        for args in (("search", "发布", "-k", "21"), ("sync", "--limit", "0"), ("distill", "--limit", "1001"),
                     ("timeline", "f_fixture", "--around", "-1"), ("show", "f_fixture", "--evidence-page", "0"),
                     ("search", "发布", "--project", "global", "--cwd", str(w.project)),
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
        self.assertLessEqual(len(raw), 600)
        self.assertEqual(found["items"][0]["public_id"], first)
        self.assertEqual(found["health_warning"]["code"], "never_synced")
        detail, raw = w.call("show", first)
        self.assertLessEqual(len(raw), 1200)
        self.assertEqual(detail["evidence"][0]["source"], "manual")
        second = w.call("correct", first, "发布必须校验完整记录")[0]["new_id"]
        self.assertEqual(w.call("correct", first, "再校验", expected=7)[0]["error"]["code"], "E_CONFLICT")
        self.assertEqual(w.call("timeline", second, "--around", "0")[0]["anchor"]["public_id"], second)
        self.assertEqual(w.call("forget", second)[0]["forgotten_versions"], 2)
        self.assertEqual(w.call("show", first, expected=6)[0]["error"]["code"], "E_NOT_FOUND")
        self.assertEqual(w.call("search", "发布", *explicit)[0]["items"], [])
        self.assertEqual(w.call("search", "发布", "--since", "2026-01-01T12:30", expected=2)[0]["error"]["code"], "E_USAGE")
        self.assertEqual(w.call("search", "发布", "--since", "2026-01-01")[0]["items"], [])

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
        self.assertIn("rendered_revision", failed["render"])
        self.assertTrue(failed["degraded"])
        self.assertEqual(w.call("status")[0]["sync"]["state"], "degraded")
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
        self.assertTrue(w.call("status")[0]["views"]["pending"])
        target.unlink()
        old.rename(target)
        repaired = w.call("sync")[0]
        self.assertEqual(repaired["distill"]["facts_created"], 0)
        self.assertFalse(repaired["degraded"])
        self.assertEqual(w.call("status")[0]["sync"]["state"], "healthy")
        self.assertNotIn("health_warning", w.call("search", "发布")[0])
        self.assertFalse(w.call("status")[0]["views"]["pending"])

    def test_previews_and_doctor_are_read_only_with_provider_selected(self):
        """
        独立比较状态和文件，确保预演与诊断无请求、账本或心跳副作用。

        @return 无。
        """
        w = self.ws
        w.call("init")
        self.source().thread(at=time.time_ns() // 1_000_000 - 1_500_000)
        with HTTPStub() as server:
            w.configure(distill={"provider": "openai_compatible", "external_projects": ["fixture-project"],
                                 "openai_compatible": {"model": "fixture", "base_url": server.base}})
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
            self.assertEqual(len(server.requests), 1)

    def test_heartbeat_boundary_circuit_and_lightweight_search(self):
        """
        验证 2 倍周期边界、失联、熔断和不触发重型诊断的检索。

        @return 无。
        """
        cfg, con = self.memory(distill={"provider": "openai_compatible", "openai_compatible": {"model": "fixture"}})
        self.source()
        self.assertEqual(status(con, cfg, AT)["sync"]["state"], "never_synced")
        with patch("easy_memory.diagnostics.check_scheduler", side_effect=AssertionError("search must not probe")), \
             patch("easy_memory.diagnostics.check_source", side_effect=AssertionError("search must not read source")):
            self.assertEqual(search(con, cfg, "发布", AT)["health_warning"]["code"], "never_synced")
            record_heartbeat(cfg, scan_at=AT, sync_at=AT)
            self.assertNotIn("health_warning", search(con, cfg, "发布", AT + 600_000))
            self.assertEqual(search(con, cfg, "发布", AT + 600_001)["health_warning"]["code"], "stale")
            ledger = BudgetManager(con, cfg)
            with transaction(con):
                for i in range(3):
                    queued = job(con, i)
                    self.assertIsNone(ledger.reserve(queued, AT + i, 10, 3))
                    ledger.mark_unknown(queued, AT + i + 1, "E_PROVIDER_HTTP")
            output = search(con, cfg, "发布", AT + 4)
            self.assertEqual(output["health_warning"]["code"], "circuit_open")
            self.assertLessEqual(len((canonical_json(output) + "\n").encode()), 600)
        probe = lambda label: (True, 8)
        self.assertEqual(doctor(con, cfg, AT + 4, scheduler_probe=probe)["sync"]["state"], "degraded")
        self.assertEqual(status(con, cfg, AT + 4, scheduler_probe=probe)["scheduler"]["last_exit_code"], 8)
