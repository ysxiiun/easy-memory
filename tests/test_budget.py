"""
验证账期、一次性预占、未知计费和跨进程持久熔断。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
import subprocess
import sys
import time
from contextlib import closing
from datetime import UTC, datetime
from unittest.mock import patch

from easy_memory.budget import BudgetManager
from easy_memory.database import connect_read, transaction
from easy_memory.diagnostics import (
    MAX_HEARTBEAT_AT, check_provider, circuit_reset_at, read_heartbeat, record_heartbeat, status,
)
from easy_memory.distill import distill
from easy_memory.distillers.base import ProviderError, ProviderResponse
from easy_memory.models import Usage
from easy_memory.scan import scan
from easy_memory.util import now_ms
from tests.fixtures.http_stub import HTTPStub
from tests.support import AT, IsolatedTest


def job(con, ordinal: int) -> int:
    """
    用独立 SQL 构造最小合法账本所有者，不替代生产预算函数。

    @param con 本次合成记忆库的连接。
    @param ordinal 伪任务编号。
    @return 所建任务的主键。
    """
    con.execute("INSERT OR IGNORE INTO sessions VALUES(900,1,'fixture',0,0,0,'fixture',2,'ready')")
    return con.execute("INSERT INTO distill_jobs(session_id,input_hash,snapshot_hash,state,created_at) VALUES(900,?,?,'running',?)",
                       (str(ordinal), "snapshot", AT)).lastrowid


class BudgetTest(IsolatedTest):

    """
    对账调用次数、期间、真实用量、持久状态和崩溃边界。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def test_compact_candidate_cooldown_counts_only_two_consecutive_same_inputs(self):
        """
        按实际整理账本顺序确认跨模型连续性、冷却边界和预占阻断优先级。

        @return 无。
        """
        cfg, con = self.memory(distill={"provider": "openai_compatible"})
        budget = BudgetManager(con, cfg)
        key, other = "a" * 64, "b" * 64
        end = AT + 3_600_001

        def record(at, model, input_key, error):
            """
            用实际预占及结算登记一次历史供应商尝试。

            @param at 本次结束时点。
            @param model 实际模型。
            @param input_key 整理输入指纹。
            @param error 候选、过滤或供应商结算原因。
            @return 无。
            """
            with transaction(con):
                entry, reason = budget.reserve_compact(1, input_key, at, 10, 4, model=model, force=True)
                self.assertIsNone(reason)
                budget.settle_entry(entry, at, Usage(10, 2), error)

        record(AT, "A", key, "E_CANDIDATE_INVALID")
        record(end, "B", key, "E_CANDIDATE_INVALID:json_invalid")
        self.assertIsNone(budget.compact_blocker(1, key, end, model="A", force=False))
        record(end + 1, "A", key, "E_CANDIDATE_INVALID")
        for offset, reason in ((-1, "candidate_cooldown"), (0, None), (1, None)):
            self.assertEqual(budget.compact_blocker(1, key, end + 1 + 3_600_000 + offset, model="C", force=False), reason)
        self.assertIsNone(budget.compact_blocker(1, other, end + 1, model="A", force=False))
        self.assertIsNone(budget.compact_blocker(1, key, end + 1, model="A", force=True))
        self.assertEqual(budget.circuit_state(end + 1, model="A")["failures"], 0)
        with transaction(con):
            self.assertEqual(budget.reserve_compact(1, key, end + 2, 10, 4, model="C"), (None, "candidate_cooldown"))
            entry, _ = budget.reserve_compact(1, key, end + 2, 10, 4, model="C", force=True)
            for force in (False, True):
                self.assertEqual(budget.compact_blocker(1, key, end + 2, model="A", force=force), "interrupted_request")
            budget.settle_entry(entry, end + 2, None, "E_PROVIDER_INTERRUPTED")
            self.assertEqual(budget.compact_blocker(1, key, end + 2, model="C", force=True), "interrupted_request")
            self.assertIsNone(budget.compact_blocker(1, key, end + 2, model="A", force=False))
        for i, (input_key, error) in enumerate(((key, None), (key, "FILTERED:truncated=1"), (other, "E_CANDIDATE_INVALID"))):
            with self.subTest(error=error):
                at = end + 10 + 3 * i
                record(at, "A", key, "E_CANDIDATE_INVALID")
                record(at + 1, "B", key, "E_CANDIDATE_INVALID")
                record(at + 2, "A", input_key, error)
                self.assertIsNone(budget.compact_blocker(1, key, at + 2, model="A", force=False))

    def test_day_month_exact_remaining_and_unknown_usage(self):
        """
        额度刚好够可领取，超过一单位拒绝；未知用量保留跨日月占用。

        @return 无。
        """
        cfg, con = self.memory(distill={"provider": "openai_compatible"}, budget={"daily_input_tokens": 10,
                               "daily_output_tokens": 5, "monthly_calls": 1})
        ledger = BudgetManager(con, cfg)
        midnight = int(datetime(2026, 1, 31, tzinfo=UTC).timestamp() * 1000)
        with transaction(con):
            first = job(con, 1)
            second = job(con, 2)
            self.assertEqual(ledger.reserve(first, midnight - 1, 11, 5, model=""), (None, "budget_exhausted"))
            entry, reason = ledger.reserve(first, midnight - 1, 10, 5, model="")
            self.assertIsNotNone(entry)
            self.assertIsNone(reason)
            self.assertEqual(ledger.summarize(midnight - 1)["day"]["remaining"]["input_tokens"], 0)
            self.assertEqual(ledger.summarize(midnight - 1)["day"]["reserved_calls"], 1)
            ledger.settle_entry(entry, midnight, None)
            self.assertEqual(ledger.reserve(first, midnight, 1, 1, model=""), (None, "interrupted_request"))
            self.assertEqual(ledger.reserve(second, midnight, 1, 1, model=""), (None, "budget_exhausted"))
            summary = ledger.summarize(midnight)
            self.assertEqual(summary["day"]["calls"], 0)
            self.assertEqual(summary["month"]["unknown_calls"], 1)
            self.assertEqual(summary["month"]["input_tokens"], 10)
            self.assertIsNotNone(ledger.reserve(second, midnight + 86_400_000, 1, 1, model="")[0])
        self.assertEqual(ledger.summarize(midnight + 86_400_000)["month"]["calls"], 1)

    def test_three_stable_failures_cooldown_and_model_isolation(self):
        """
        三次失败后熔断一小时，重连仍遵守时间边界，成功后清零连续失败。

        @return 无。
        """
        cfg, con = self.memory(distill={"provider": "openai_compatible"})
        ledger = BudgetManager(con, cfg)
        model = "fixture-a"
        ended = AT + 3000
        with transaction(con):
            for i, error in enumerate(("E_PROVIDER_TRANSPORT", "E_PROVIDER_RESPONSE", "E_PROVIDER_TIMEOUT")):
                work = job(con, i)
                entry, reason = ledger.reserve(work, AT + i * 1000, 30, 8, model=model)
                self.assertIsNone(reason)
                ledger.settle_entry(entry, AT + (i + 1) * 1000, None, error)
                self.assertEqual(ledger.circuit_state(AT + (i + 1) * 1000, model=model)["failures"], i + 1)
            fourth = job(con, 4)
            self.assertEqual(ledger.reserve(fourth, ended, 30, 8, model=model), (None, "circuit_open"))
        until = ended + 3_600_000
        with closing(connect_read(cfg.db)) as read:
            again = BudgetManager(read, cfg)
            self.assertTrue(again.circuit_state(until - 1, model=model)["open"])
            self.assertFalse(again.circuit_state(until, model=model)["open"])
        self.assertFalse(ledger.circuit_state(ended, model="fixture-b")["open"])
        with transaction(con):
            entry, reason = ledger.reserve(fourth, until, 30, 8, model=model)
            self.assertIsNone(reason)
            ledger.settle_entry(entry, until + 1, Usage(30, 8))
        self.assertEqual(ledger.circuit_state(until + 1, model=model), {"open": False, "failures": 0, "until": None})
        self.assertEqual(self.ws.query("SELECT count(*) FROM usage_ledger"), [(4,)])

    def test_reset_circuit_counts_only_new_faults_and_opens_again(self):
        """
        验证水位包含等于边界的故障，新故障以结束时刻计数并能再次熔断。

        @return 无。
        """
        cfg, con = self.memory(distill={"provider": "qoder_cli"})
        ledger = BudgetManager(con, cfg)
        model, reset_at = "fixture", AT + 3
        with transaction(con):
            for i in range(3):
                entry, reason = ledger.reserve(job(con, i), AT + i, 30, 8, model=model)
                self.assertIsNone(reason)
                ledger.settle_entry(entry, AT + i + 1, None, "E_PROVIDER_TIMEOUT")
        self.assertTrue(ledger.circuit_state(reset_at, model=model)["open"])
        record_heartbeat(cfg, circuit_reset_at={"qoder_cli:fixture": reset_at})
        self.assertEqual(ledger.circuit_state(reset_at, model=model), {"open": False, "failures": 0, "until": None})
        with transaction(con):
            for i, error in enumerate(("E_PROVIDER_HTTP", "E_PROVIDER_RESPONSE", "E_PROVIDER_TIMEOUT")):
                started = reset_at + i
                entry, reason = ledger.reserve(job(con, i + 3), started, 30, 8, model=model)
                self.assertIsNone(reason)
                ledger.settle_entry(entry, started + 1, None, error)
                circuit = ledger.circuit_state(started + 1, model=model)
                self.assertEqual((circuit["open"], circuit["failures"]), (i == 2, i + 1))
        self.assertEqual(ledger.circuit_state(reset_at + 4, model=model)["until"], "2026-01-01T01:00:00.006+00:00")
        self.assertEqual(self.ws.query("SELECT count(*) FROM usage_ledger WHERE state='unknown'"), [(6,)])

    def test_circuit_reset_reader_ignores_invalid_entries(self):
        """
        验证坏水位不会污染合法记录，兼容空默认模型、带冒号的标识和时间上下界。

        @return 无。
        """
        cfg, _ = self.memory()
        path = cfg.home / "run/health.json"
        valid = {"qoder_cli:": 0, "openai_compatible:ft:模型": MAX_HEARTBEAT_AT}
        bad = {"qoder_cli:bool": True, "qoder_cli:string": str(AT), "qoder_cli:negative": -1,
               "qoder_cli:future": MAX_HEARTBEAT_AT + 1, "qoder_cli:array": [], "qoder_cli:bad\ud800": AT,
               "missing-separator": AT, ":model": AT, "openai_compatible:": AT,
               "qoder_cli:" + "a" * 1024: AT}
        path.write_text(json.dumps({"last_sync_at": AT, "circuit_reset_at": {**valid, **bad}}), encoding="utf-8")
        self.assertEqual(read_heartbeat(cfg), {"last_sync_at": AT, "circuit_reset_at": valid})
        self.assertEqual(circuit_reset_at(cfg, "qoder_cli", ""), 0)
        self.assertEqual(circuit_reset_at(cfg, "openai_compatible", "ft:模型"), MAX_HEARTBEAT_AT)
        self.assertIsNone(circuit_reset_at(cfg, "qoder_cli", "bool"))
        for malformed in ("true", "[]", "{"):
            with self.subTest(malformed=malformed):
                path.write_text(malformed, encoding="utf-8")
                self.assertEqual(read_heartbeat(cfg), {})
        path.write_text(json.dumps({"last_sync_at": AT, "circuit_reset_at": []}), encoding="utf-8")
        self.assertEqual(read_heartbeat(cfg), {"last_sync_at": AT})

    def test_heartbeat_preserves_and_bounds_reset_history(self):
        """
        验证读取和合并均裁剪水位条数，长键也不让落盘结果超出读取上限。

        @return 无。
        """
        cfg, _ = self.memory()
        path = cfg.home / "run/health.json"
        resets = {f"qoder_cli:model-{i}": AT + i for i in range(70)}
        path.write_text(json.dumps({"last_sync_at": AT, "circuit_reset_at": resets}), encoding="utf-8")
        self.assertGreater(path.stat().st_size, 2048)
        retained = {f"qoder_cli:model-{i}": AT + i for i in range(6, 70)}
        self.assertEqual(read_heartbeat(cfg)["circuit_reset_at"], retained)
        record_heartbeat(cfg, scan_at=AT - 1, sync_at=AT, sync_error="E_PROVIDER_TIMEOUT")
        record_heartbeat(cfg, progress_at=AT + 1, circuit_reset_at={"qoder_cli:next": AT + 70})
        retained.pop("qoder_cli:model-6")
        retained["qoder_cli:next"] = AT + 70
        self.assertEqual(read_heartbeat(cfg)["circuit_reset_at"], retained)

        long_keys = {f"qoder_cli:{'模型' * 40}-{i}": AT + 100 + i for i in range(48)}
        record_heartbeat(cfg, circuit_reset_at=long_keys, clear_sync_error=True)
        marker = read_heartbeat(cfg)
        capped = marker.pop("circuit_reset_at")
        self.assertEqual(marker, {"last_scan_at": AT - 1, "last_sync_at": AT, "sync_progress_at": AT + 1})
        self.assertLessEqual(path.stat().st_size, 8192)
        self.assertEqual(capped[f"qoder_cli:{'模型' * 40}-47"], AT + 147)
        self.assertNotIn("qoder_cli:model-69", capped)
        self.assertLess(len(capped), len(long_keys))

    def test_candidate_rejections_reset_provider_failure_streak(self):
        """
        供应商正常回包但候选无效时保留用量及错误码，不延续供应商故障序列。

        @return 无。
        """
        cfg, con = self.memory(distill={"provider": "qoder_cli"})
        ledger = BudgetManager(con, cfg)
        calls = (("E_PROVIDER_TRANSPORT", None, 1), ("E_PROVIDER_TIMEOUT", None, 2),
                 *(("E_CANDIDATE_INVALID", Usage(30, 8), 0),) * 3)
        with transaction(con):
            for i, (error, usage, failures) in enumerate(calls):
                at = AT + i * 1000
                work = job(con, i)
                entry, reason = ledger.reserve(work, at, 30, 8, model="")
                self.assertIsNone(reason)
                ledger.settle_entry(entry, at + 1, usage, error)
                self.assertEqual(ledger.circuit_state(at + 1, model=""), {"open": False, "failures": failures, "until": None})
        self.assertIsNone(ledger.eligibility(AT + 5000, 30, 8, model=""))
        self.assertEqual(self.ws.query("SELECT state,error_code FROM usage_ledger ORDER BY id"), [
            ("unknown", "E_PROVIDER_TRANSPORT"), ("unknown", "E_PROVIDER_TIMEOUT"),
            *(("settled", "E_CANDIDATE_INVALID"),) * 3,
        ])

    def test_unlimited_budgets_account_for_overruns_without_blocking(self):
        """
        关闭日月上限仍按实结算；输入或输出高于预占不妨碍后续调用。

        @return 无。
        """
        cfg, con = self.memory(distill={"provider": "qoder_cli"}, budget={
            "daily_calls": 0, "monthly_calls": 0,
            "daily_input_tokens": 0, "daily_output_tokens": 0,
            "monthly_input_tokens": 0, "monthly_output_tokens": 0,
            "input_micro_cny_per_million_tokens": 1_000_000,
            "output_micro_cny_per_million_tokens": 2_000_000,
        })
        ledger = BudgetManager(con, cfg)
        with transaction(con):
            for i, usage in enumerate((Usage(1352, 100), Usage(800, 298), Usage(500, 100))):
                started = AT + 2 * i
                work = job(con, i)
                entry, reason = ledger.reserve(work, started, 818, 192, model="")
                self.assertIsNone(reason)
                ledger.settle_entry(entry, started + 1, usage)
        self.assertEqual(self.ws.query("SELECT state,used_in,used_out,used_micro,error_code FROM usage_ledger ORDER BY id"),
                         [("settled", 1352, 100, 1552, None), ("settled", 800, 298, 1396, None),
                          ("settled", 500, 100, 700, None)])
        summary = ledger.summarize(AT + 5)
        for period in (summary["day"], summary["month"]):
            self.assertEqual(period["remaining"], dict.fromkeys(("calls", "input_tokens", "output_tokens", "micro_cny")))
            self.assertEqual((period["settled_calls"], period["overrun_calls"]), (3, 2))
            self.assertEqual((period["settled_input_tokens"], period["settled_output_tokens"], period["settled_micro_cny"]),
                             (2652, 498, 3648))
        self.assertEqual(summary["circuit"], {"open": False, "failures": 0, "until": None})

    def test_currency_requires_both_rates_and_rounds_up(self):
        """
        有金额门槛而价格不全拒绝外发；微元计算保守进位。

        @return 无。
        """
        cfg, con = self.memory(distill={"provider": "qoder_cli"}, budget={"daily_cost_micro_cny": 1})
        self.assertEqual(BudgetManager(con, cfg).eligibility(AT, 1, 1, model=""), "E_BUDGET_PRICE_MISSING")
        cfg = self.ws.configure(distill={"provider": "qoder_cli"}, budget={"daily_cost_micro_cny": 1,
                                "input_micro_cny_per_million_tokens": 500000,
                                "output_micro_cny_per_million_tokens": 100000})
        ledger = BudgetManager(con, cfg)
        with transaction(con):
            self.assertEqual(ledger.reserve(job(con, 1), AT, 2, 1, model=""), (None, "budget_exhausted"))
            entry, reason = ledger.reserve(job(con, 2), AT, 1, 1, model="")
            self.assertIsNotNone(entry)
            self.assertIsNone(reason)
        self.assertEqual(ledger.summarize(AT)["day"]["reserved_micro_cny"], 1)

    def test_crash_after_actual_send_never_retries_exact_job(self):
        """
        令真实 CLI 在 stub 收到 HTTP 后中断，重启只走本地降级，不重复外发。

        @return 无。
        """
        w = self.ws
        w.call("init")
        self.source().thread(at=time.time_ns() // 1_000_000 - 1_500_000)
        with HTTPStub() as server:
            w.configure(distill={"provider": "openai_compatible",
                                 "openai_compatible": {"base_url": server.base, "model": "fixture"}})
            w.call("scan")
            self.assertEqual(w.call("scan")[0]["queued"], 1)
            before = w.snapshot()
            self.assertEqual(w.call("distill", "--dry-run")[0]["estimated_provider_calls"], 1)
            self.assertEqual(w.snapshot(), before)
            self.assertEqual(server.requests, [])
            self.crash_during_reserved_request(server)
            recovered = w.call("distill")[0]
            self.assertEqual(recovered["reasons"], {"interrupted_request": 1})
            self.assertEqual(recovered["facts_created"], 1)
            self.assertEqual(recovered["provider_calls"], 0)
            self.assertEqual(len(server.requests), 1)
            self.assertEqual(w.query("SELECT state,error_code FROM usage_ledger"), [("unknown", "E_PROVIDER_INTERRUPTED")])

    def test_crash_then_new_snapshot_sends_only_new_evidence(self):
        """
        预占后进程中断，追加新轮并重复扫描；旧证据仅本地恢复。

        @return 无。
        """
        w = self.ws
        w.call("init")
        source = self.source()
        at = time.time_ns() // 1_000_000 - 1_500_000
        old, new = "旧版发布必须记录检查。", "新版发布必须验证清单。"
        source.thread("append", at=at, text=old)
        with HTTPStub() as server:
            w.configure(distill={"provider": "openai_compatible",
                                 "openai_compatible": {"base_url": server.base, "model": "fixture"}})
            w.call("scan")
            self.assertEqual(w.call("scan")[0]["queued"], 1)
            self.crash_during_reserved_request(server)
            source.add_run("append", ordinal=2, at=at + 1000, text=new)
            source.update("append", at=at + 1000)
            w.call("scan")
            self.assertEqual(w.call("scan")[0]["queued"], 2)
            self.assertEqual(w.query("SELECT state,error_code FROM usage_ledger"), [("unknown", "E_PROVIDER_INTERRUPTED")])
            preview = w.call("distill", "--dry-run")[0]
            self.assertEqual(preview["estimated_provider_calls"], 1)
            self.assertEqual(preview["reasons"], {"evidence_already_reserved": 1})
            self.assertEqual(w.call("distill", "--dry-run", "--limit", "1")[0]["estimated_provider_calls"], 1)
            resumed = w.call("distill")[0]
            self.assertEqual((resumed["provider_calls"], resumed["done"], resumed["fallback"]), (1, 1, 1))
            self.assertEqual(resumed["reasons"], {"evidence_already_reserved": 1})
            self.assertEqual(len(server.requests), 2)
            for request, expected in zip(server.requests, (old, new)):
                packet = json.loads(request[3]["messages"][1]["content"])
                self.assertEqual([e["text"] for e in packet["evidence"] if e["role"] == "user"], [expected])
            calls = w.query("""
                SELECT u.state,e.message_id FROM usage_ledger u JOIN job_events x ON x.job_id=u.job_id
                JOIN source_events e ON e.id=x.event_id ORDER BY u.id,x.seq
                """)
            self.assertEqual(calls, [("unknown", "append:user"), ("unknown", "append:reply"),
                                     ("settled", "append:2:user"), ("settled", "append:2:reply")])
            self.assertEqual(w.query("SELECT body,origin FROM facts"), [(old, "rule_only")])
            self.assertEqual(w.call("scan")[0]["queued"], 0)

    def crash_during_reserved_request(self, server):
        """
        仅中断本次测试启动且已发请求的子进程，保留真实预占事务。

        @param server 正在运行的隔离 loopback 服务。
        @return 无。
        """
        w = self.ws
        server.hold = True
        argv = [sys.executable, "-B", "-m", "easy_memory", "--home", str(w.home), "--json", "distill"]
        with subprocess.Popen(argv, cwd=w.root, env=w.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                self.assertTrue(server.received.wait(5))
                self.assertEqual(w.query("SELECT state FROM usage_ledger"), [("reserved",)])
                self.assertEqual(w.query("SELECT state FROM distill_jobs"), [("running",)])
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.communicate(timeout=5)
                server.hold = False
                server.release.set()

    def queue_clock_jobs(self, start: int, count: int, **budget):
        """
        在固定批次起点前生成真实稳定任务，外部 I/O 由各用例隔离。

        @param start 批次模拟开始时间。
        @param count 独立会话数。
        @param budget 覆盖的预算参数。
        @return 真实配置与记忆库连接。
        """
        cfg, con = self.memory(distill={"provider": "openai_compatible",
                                       "openai_compatible": {"base_url": "http://127.0.0.1:1/v1", "model": "fixture"}},
                               budget=budget)
        source = self.source()
        for i in range(count):
            source.thread(f"clock-{i}", at=start - 1_400_000, text=f"发布前必须检查第 {i} 项。")
        scan(con, cfg, start - 2)
        self.assertEqual(scan(con, cfg, start - 1)["queued"], count)
        return cfg, con

    def test_actual_usage_exhausts_active_token_caps_and_falls_back(self):
        """
        预占通过后实际结算耗尽额度，单独启用日或月限额均降级为本地规则。

        @return 无。
        """
        start = AT + 1_500_000
        cfg, con = self.queue_clock_jobs(start, 3, daily_input_tokens=6000, monthly_output_tokens=8300)
        response = ProviderResponse({"facts": []}, "openai_compatible", "fixture", Usage(6010, 8310))
        with patch("easy_memory.distillers.openai_compatible.OpenAICompatibleDistiller.generate",
                   return_value=response) as calls:
            first = distill(con, cfg, start, limit=1, clock=lambda: start)
            self.assertEqual((first["provider_calls"], first["done"], first["reasons"]), (1, 1, {}))
            caps = (("daily", "day", "input_tokens", 6000, 6010),
                    ("monthly", "month", "output_tokens", 8300, 8310))
            for prefix, period, metric, cap, used in caps:
                with self.subTest(period=period):
                    limited = self.ws.configure(distill=cfg.distill, budget={f"{prefix}_{metric}": cap})
                    summary = BudgetManager(con, limited).summarize(start + 1)[period]
                    self.assertEqual((summary[metric], summary["remaining"][metric]), (used, 0))
                    result = distill(con, limited, start + 1, limit=1, clock=lambda: start + 1)
                    self.assertEqual((result["provider_calls"], result["fallback"], result["reasons"]),
                                     (0, 1, {"budget_exhausted": 1}))
            self.assertEqual(calls.call_count, 1)
        self.assertEqual(self.ws.query("SELECT origin FROM facts ORDER BY id"), [("rule_only",)] * 2)

    def test_cli_preview_checks_one_call_limit_and_static_provider_settings(self):
        """
        两个任务的预演只计划一笔允许的调用，错误配置均不计作调用。

        @return 无。
        """
        w = self.ws
        self.queue_clock_jobs(now_ms(), 2)
        with HTTPStub() as server:
            base = {"model": "fixture", "base_url": server.base}
            cases = (("openai_compatible", base, 1, "budget_exhausted", 1),
                     ("openai_compatible", {**base, "model": ""}, 0, "E_PROVIDER_CONFIG", 2),
                     ("openai_compatible", {**base, "model": "", "distill_model": "首选（A）"}, 1, "budget_exhausted", 1),
                     ("openai_compatible", {**base, "base_url": server.base + "?fixture=1"}, 0, "E_PROVIDER_CONFIG", 2),
                     ("openai_compatible", {**base, "api_key_env": "EMEM_FIXTURE_MISSING"}, 0, "E_PROVIDER_KEY_MISSING", 2),
                     ("qoder_cli", {"executable": str(w.root / "missing-executable")}, 0, "E_PROVIDER_EXECUTABLE", 2))
            for provider, settings, expected, reason, count in cases:
                with self.subTest(provider=provider, reason=reason):
                    w.configure(distill={"provider": provider, provider: settings},
                                budget={"daily_calls": 1})
                    before = w.snapshot()
                    preview, _ = w.call("distill", "--dry-run")
                    self.assertEqual((preview["selected"], preview["estimated_provider_calls"], preview["provider_calls"]),
                                     (2, expected, 0))
                    self.assertEqual(preview["reasons"], {reason: count})
                    self.assertEqual(preview["budget"]["day"]["remaining"]["calls"], 1)
                    self.assertEqual(w.snapshot(), before)
            self.assertEqual(server.requests, [])

    def test_runtime_fallback_cools_down_across_batches_and_reprobes_at_boundary(self):
        """
        用真实 HTTP 核验当次换模、批内沿用、毫秒边界、首选再失败顺延以及恢复清除。

        @return 无。
        """
        w = self.ws
        started = AT + 1_500_000
        _, con = self.queue_clock_jobs(started, 5)
        primary, fallback = "Test（A）", "Test-Fallback（b）"
        with HTTPStub() as server:
            cfg = w.configure(distill={"provider": "openai_compatible", "openai_compatible": {
                "base_url": server.base, "distill_model": primary, "distill_fallback_model": fallback}})
            self.assertTrue(check_provider(cfg)["available"])
            success = server.body
            failure = ["response"]

            def respond(payload):
                """
                根据实际目标选择响应，首选可在不同轮次产生独立故障。

                @param payload loopback 服务收到的完整请求。
                @return 实际发送到适配器的 HTTP 正文。
                """
                server.status = 503 if payload["model"] == primary and failure[0] == "http" else 200
                return b"{}" if payload["model"] == primary and failure[0] else success

            server.respond = respond
            first = distill(con, cfg, started, limit=2, clock=lambda: started)
            self.assertEqual((first["done"], first["fallback"], first["provider_calls"], first["reasons"]), (2, 0, 3, {}))
            attempts = w.query("SELECT job_id,model,state,error_code FROM usage_ledger ORDER BY id")
            self.assertEqual(attempts[0][0], attempts[1][0])
            self.assertEqual([row[1:] for row in attempts], [(primary, "unknown", "E_PROVIDER_RESPONSE"),
                             (fallback, "settled", None), (fallback, "settled", None)])

            cutoff = started + 3_600_000
            record_heartbeat(cfg, sync_at=started)
            healthy = status(con, cfg, started)
            self.assertEqual((healthy["sync"]["state"], healthy["degraded"], healthy["health_warning"]["code"]),
                             ("healthy", False, "model_fallback"))
            self.assertEqual(healthy["model_fallbacks"], [{"stage": "distill", "provider": "openai_compatible",
                             "primary_model": primary, "fallback_model": fallback, "error_code": "E_PROVIDER_RESPONSE",
                             "failed_at": started, "retry_after": cutoff}])
            self.assertIn(f"已切换至备选 {fallback}", healthy["health_warning"]["message"])
            before = w.snapshot()
            with closing(connect_read(cfg.db)) as read:
                preview = distill(read, cfg, cutoff - 1, dry_run=True, limit=1)
            self.assertEqual((preview["estimated_provider_calls"], preview["provider_calls"]), (1, 0))
            self.assertEqual(w.snapshot(), before)
            self.assertEqual(len(server.requests), 3)
            self.assertEqual(distill(con, cfg, cutoff - 1, limit=1, clock=lambda: cutoff - 1)["done"], 1)
            self.assertEqual(w.query("SELECT retry_after FROM model_fallbacks"), [(cutoff,)])

            failure[0] = "http"
            at_boundary = distill(con, cfg, cutoff, limit=1, clock=lambda: cutoff)
            self.assertEqual((at_boundary["done"], at_boundary["fallback"], at_boundary["provider_calls"]), (1, 0, 2))
            resumed_at = cutoff + 3_600_000
            self.assertEqual(w.query("SELECT error_code,failed_at,retry_after FROM model_fallbacks"),
                             [("E_PROVIDER_HTTP", cutoff, resumed_at)])
            failure[0] = ""
            self.assertIn("待复探", status(con, cfg, resumed_at)["health_warning"]["message"])
            resumed = distill(con, cfg, resumed_at, clock=lambda: resumed_at)
            self.assertEqual((resumed["done"], resumed["provider_calls"]), (1, 1))
            self.assertEqual(w.query("SELECT * FROM model_fallbacks"), [])
            self.assertEqual([entry[3]["model"] for entry in server.requests],
                             [primary, fallback, fallback, fallback, primary, fallback, primary])
            self.assertEqual(w.query("SELECT reserved_in,reserved_out FROM usage_ledger ORDER BY id"),
                             [(int(entry[2]["Content-Length"]), 8192) for entry in server.requests])

    def test_invalid_candidates_filtering_and_budget_limit_do_not_switch_models(self):
        """
        候选解析失败、逐条过滤和首选额度不足都不会额外尝试备选或建立冷却状态。

        @return 无。
        """
        at = AT + 1_500_000
        _, con = self.queue_clock_jobs(at, 3)
        with HTTPStub() as server:
            cfg = self.ws.configure(distill={"provider": "openai_compatible", "openai_compatible": {
                "base_url": server.base, "distill_model": "A", "distill_fallback_model": "B"}}, budget={"daily_calls": 2})
            def respond(payload):
                """
                依次返回无效文档及证据编号无效的单条候选。

                @param payload 实际收到的脱敏请求。
                @return 含可信用量的合成 HTTP 信封。
                """
                self.assertEqual(payload["model"], "A")
                content = "{" if len(server.requests) == 1 else json.dumps({"facts": [
                    {"kind": "rule", "text": "发布前检查", "evidence_ids": ["e-not-sent"]}]})
                return json.dumps({"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
                                   "usage": {"prompt_tokens": 23, "completion_tokens": 7}}).encode()

            server.respond = respond
            report = distill(con, cfg, at, clock=lambda: at)
            self.assertEqual((report["provider_calls"], report["done"], report["fallback"]), (2, 1, 2))
            self.assertEqual(report["reasons"], {"E_CANDIDATE_INVALID": 1, "budget_exhausted": 1})
            self.assertEqual(report["filtered_reasons"], {"json_invalid": 1, "invalid_evidence": 1})
            self.assertEqual(self.ws.query("SELECT model,state,used_in FROM usage_ledger ORDER BY id"),
                             [("A", "settled", 23), ("A", "settled", 23)])
            self.assertEqual(self.ws.query("SELECT * FROM model_fallbacks"), [])

    def test_unknown_remains_fully_reserved_and_blocks_unaffordable_fallback(self):
        """
        首选已发送但超时，其全额预占耗尽额度；备选没有调用或账本，保留实际本地结果。

        @return 无。
        """
        at = AT + 1_500_000
        _, con = self.queue_clock_jobs(at, 1)
        cfg = self.ws.configure(distill={"provider": "openai_compatible", "openai_compatible": {
            "base_url": "http://127.0.0.1:1/v1", "distill_model": "A", "distill_fallback_model": "B"}},
            budget={"daily_output_tokens": 8192})
        with patch("easy_memory.distillers.openai_compatible.OpenAICompatibleDistiller.generate",
                   side_effect=ProviderError("E_PROVIDER_TIMEOUT")) as call:
            report = distill(con, cfg, at, clock=lambda: at)
        self.assertEqual(call.call_count, 1)
        self.assertEqual((report["fallback"], report["provider_calls"], report["reasons"]), (1, 1, {"budget_exhausted": 1}))
        self.assertEqual(self.ws.query("SELECT model,state,reserved_out,used_out,error_code FROM usage_ledger"),
                         [("A", "unknown", 8192, None, "E_PROVIDER_TIMEOUT")])
        summary = BudgetManager(con, cfg).summarize(at)
        for period in (summary["day"], summary["month"]):
            self.assertEqual((period["calls"], period["unknown_calls"], period["output_tokens"]), (1, 1, 8192))
        self.assertEqual(self.ws.query("SELECT origin FROM facts"), [("rule_only",)])

    def test_reserved_and_unknown_replay_rules_scope_by_state_and_target(self):
        """
        活跃预占跨模型与供应商互斥；同目标未知阻断重叠证据，备选结算后不阻断新任务。

        @return 无。
        """
        from dataclasses import replace

        cfg, con = self.memory(distill={"provider": "openai_compatible"})
        ledger = BudgetManager(con, cfg)
        other = BudgetManager(con, replace(cfg, distill={**cfg.distill, "provider": "qoder_cli"}))
        key = "a" * 64
        with transaction(con):
            first, overlap = job(con, 1), job(con, 2)
            evidence = con.execute("""
                INSERT INTO source_events(session_id,event_key,revision,role,occurred_at,source_updated,content_hash,current)
                VALUES(900,'overlap',1,'user',?,?,'fixture',1) RETURNING id
                """, (AT, AT)).fetchone()[0]
            con.executemany("INSERT INTO job_events VALUES(?,1,?)", ((first, evidence), (overlap, evidence)))
            a, why = ledger.reserve(first, AT, 20, 5, model="A")
            self.assertIsNone(why)
            c, why = ledger.reserve_compact(1, key, AT, 30, 8, model="A")
            self.assertIsNone(why)
            for manager, model in ((ledger, "A"), (ledger, "B"), (other, "A")):
                self.assertEqual(manager.replay_blocker(first, model=model), "interrupted_request")
                self.assertEqual(manager.replay_blocker(overlap, model=model), "evidence_already_reserved")
                self.assertEqual(manager.compact_replay_blocker(1, key, model=model), "interrupted_request")
            self.assertEqual(self.ws.query("SELECT state FROM usage_ledger"), [])
            for entry in (a, c):
                ledger.settle_entry(entry, AT + 1, None, "E_PROVIDER_TIMEOUT")
            self.assertEqual(ledger.replay_blocker(first, model="A"), "interrupted_request")
            self.assertEqual(ledger.replay_blocker(overlap, model="A"), "evidence_already_reserved")
            self.assertEqual(ledger.compact_replay_blocker(1, key, model="A"), "interrupted_request")
            self.assertIsNone(other.replay_blocker(overlap, model="A"))
            self.assertIsNone(other.compact_replay_blocker(1, key, model="A"))
            b, why = ledger.reserve(first, AT + 2, 10, 1, model="B")
            self.assertIsNone(why)
            ledger.settle_entry(b, AT + 3, Usage(10, 1))
            self.assertEqual(ledger.replay_blocker(first, model="B"), "interrupted_request")
            self.assertIsNotNone(ledger.reserve(overlap, AT + 4, 11, 1, model="B")[0])
            self.assertIsNotNone(ledger.reserve_compact(1, key, AT + 4, 15, 1, model="B")[0])
        self.assertEqual(self.ws.query("SELECT model,state FROM usage_ledger ORDER BY id"),
                         [("A", "unknown"), ("A", "unknown"), ("B", "settled"), ("B", "reserved"), ("B", "reserved")])

    def test_preview_accumulates_each_day_and_month_metric_after_settlement(self):
        """
        日月的调用、输入、输出和费用分别可限制本批，实际余额不因预演改变。

        @return 无。
        """
        w = self.ws
        start = AT + 1_500_000
        _, con = self.queue_clock_jobs(start, 3)
        with HTTPStub() as server:
            options = {"provider": "openai_compatible",
                       "openai_compatible": {"base_url": server.base, "model": "fixture"}}
            rates = {"input_micro_cny_per_million_tokens": 1_000_000, "output_micro_cny_per_million_tokens": 1_000_000}
            cfg = w.configure(distill=options, budget=rates)
            settled = distill(con, cfg, start, limit=1, clock=lambda: start)
            self.assertEqual(settled["provider_calls"], 1)
            _, _, headers, body = server.requests[0]
            request_in, max_out = int(headers["Content-Length"]), body["max_tokens"]
            caps = (("calls", "calls", 1, 1), ("input_tokens", "input_tokens", 42, request_in),
                    ("output_tokens", "output_tokens", 7, max_out), ("cost_micro_cny", "micro_cny", 49, request_in + max_out))
            for prefix, period in (("daily", "day"), ("monthly", "month")):
                for setting, metric, used, available in caps:
                    with self.subTest(period=period, metric=metric):
                        cfg = w.configure(distill=options, budget={**rates, f"{prefix}_{setting}": used + available})
                        before = w.snapshot()
                        with closing(connect_read(cfg.db)) as read:
                            preview = distill(read, cfg, start + 1, dry_run=True)
                            self.assertFalse(read.in_transaction)
                        self.assertEqual((preview["selected"], preview["estimated_provider_calls"]), (2, 1))
                        self.assertEqual(preview["reasons"], {"budget_exhausted": 1})
                        self.assertEqual(preview["budget"][period]["remaining"][metric], available)
                        self.assertEqual(w.snapshot(), before)
            self.assertEqual(len(server.requests), 1)

    def check_batch_boundary(self, midnight: int, *, month: bool):
        """
        第一笔跨界结束、第二笔消耗新账期额度、第三笔在新账期被拒绝。

        @param midnight 被跨越的 UTC 午夜。
        @param month 本例是否只有月调用数受限。
        @return 无。
        """
        start = midnight - 1
        cfg, con = self.queue_clock_jobs(start, 3, **{"monthly_calls" if month else "daily_calls": 1})
        now, durations = start, iter((2000, 1000))

        def receive(packet, limits):
            """
            在供应商边界推进可控时间并返回已确认的小额用量。

            @param packet 真实准备好的证据包。
            @param limits 真实执行使用的限制。
            @return 合成成功响应。
            """
            nonlocal now
            now += next(durations)
            return ProviderResponse({"facts": []}, "openai_compatible", "fixture", Usage(27, 6))

        with patch("easy_memory.distillers.openai_compatible.OpenAICompatibleDistiller.generate", side_effect=receive) as calls:
            result = distill(con, cfg, start, clock=lambda: now)
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(result["reasons"], {"budget_exhausted": 1})
        self.assertEqual(self.ws.query("SELECT started_at,ended_at FROM usage_ledger ORDER BY id"),
                         [(start, midnight + 1999), (midnight + 1999, midnight + 2999)])
        ledger = BudgetManager(con, cfg)
        booked = "month" if month else "day"
        self.assertEqual(ledger.summarize(start)[booked]["calls"], 1)
        self.assertEqual(ledger.summarize(now)[booked]["calls"], 1)

    def test_batch_day_boundary_uses_live_reservation_time(self):
        """
        同一自然月内，跨日批次按各实际开始时间记入日额度。

        @return 无。
        """
        self.check_batch_boundary(int(datetime(2026, 1, 2, tzinfo=UTC).timestamp() * 1000), month=False)

    def test_batch_month_boundary_uses_live_reservation_time(self):
        """
        月末批次在新自然月重新判断月调用上限。

        @return 无。
        """
        self.check_batch_boundary(int(datetime(2026, 2, 1, tzinfo=UTC).timestamp() * 1000), month=True)

    def test_batch_failure_cooldown_uses_latest_request_end(self):
        """
        不等时长的连续失败按序落账，熔断以最后实际请求结束为准。

        @return 无。
        """
        start = AT + 1_500_000
        cfg, con = self.queue_clock_jobs(start, 4)
        now, durations = start, iter((2000, 1000, 500))

        def fail(packet, limits):
            """
            在外部 I/O 边界模拟时长不同的发送后失败。

            @param packet 真实准备好的证据包。
            @param limits 真实执行使用的限制。
            @return 无，该边界始终失败。
            @throws ProviderError 本次请求已经发出但响应超时。
            """
            nonlocal now
            now += next(durations)
            raise ProviderError("E_PROVIDER_TIMEOUT")

        with patch("easy_memory.distillers.openai_compatible.OpenAICompatibleDistiller.generate", side_effect=fail):
            result = distill(con, cfg, start, clock=lambda: now)
        self.assertEqual(result["provider_calls"], 3)
        self.assertEqual(result["reasons"], {"E_PROVIDER_TIMEOUT": 3, "circuit_open": 1})
        self.assertEqual(self.ws.query("SELECT started_at,ended_at,state FROM usage_ledger ORDER BY id"),
                         [(start, start + 2000, "unknown"), (start + 2000, start + 3000, "unknown"),
                          (start + 3000, start + 3500, "unknown")])
        budget = BudgetManager(con, cfg)
        cutoff = start + 3500 + 3_600_000
        self.assertTrue(budget.circuit_state(cutoff - 1, model="fixture")["open"])
        self.assertFalse(budget.circuit_state(cutoff, model="fixture")["open"])
