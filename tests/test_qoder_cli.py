"""
通过实际伪进程验证 Qoder 无头协议、响应和终止边界。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
import os
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from easy_memory.compact import compact
from easy_memory.database import transaction
from easy_memory.distill import distill
from easy_memory.distillers.base import ProviderError
from easy_memory.distillers.qoder_cli import QoderCliDistiller
from easy_memory.errors import EmemError
from easy_memory.facts import add_fact
from easy_memory.models import CompactFact, CompactPacket, Evidence, EvidencePacket, Kind
from easy_memory.scan import scan
from easy_memory.validation import validate_compact_result
from tests.support import AT, FIXTURES, IsolatedTest


class QoderCliTest(IsolatedTest):

    """
    注入真实执行的伪供应商，不查找或启动用户安装的 Qoder。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def setUp(self):
        """
        只在本次临时根准备可执行 fixture 和证据包。

        @return 无。
        """
        super().setUp()
        w = self.ws
        self.bin = w.root / "fake-qoder"
        self.bin.write_bytes(b"#!/usr/bin/env python3\n" + (FIXTURES / "fake_qoder.py").read_bytes())
        self.bin.chmod(0o700)
        self.report = w.root / "capture.json"
        cfg, self.con = self.memory(distill={"qoder_cli": {"executable": str(self.bin), "model": "fixture-model"}})
        self.provider = QoderCliDistiller(cfg.distill["qoder_cli"], cfg.home / "run")
        self.limits = replace(cfg.limits, timeout_seconds=5, max_response_bytes=4096)
        self.packet = EvidencePacket("p_fixture", (Evidence("e1", "user", "发布必须保留记录", 999),), 4)

    def run_fake(self, mode: str, packet=None):
        """
        对真实适配器注入隔离环境运行一次伪供应商。

        @param mode 伪进程输出模式。
        @param packet 可选的整理输入；默认使用蒸馏证据夹具。
        @return 合约结果，错误由调用方断言。
        """
        environment = {**self.ws.env, "EMEM_FIXTURE_MODE": mode, "EMEM_FIXTURE_REPORT": str(self.report)}
        with patch.dict(os.environ, environment, clear=True):
            return self.provider.generate(self.packet if packet is None else packet, self.limits)

    def test_actual_arguments_and_isolation(self):
        """
        argv 的空值是独立参数，证据仅从 stdin 到达且空目录及时清理。

        @return 无。
        """
        result = self.run_fake("success")
        seen = json.loads(self.report.read_bytes())
        argv = seen["argv"]
        for flag in ("-p", "--no-session-persistence", "--strict-mcp-config"):
            self.assertIn(flag, argv)
        expected = {"--tools": "", "--mcp-config": '{"mcpServers":{}}', "--setting-sources": "",
                    "--thinking": "disabled", "--max-model-request-retries": "0", "-o": "json",
                    "--max-output-tokens": "2048", "--model": "fixture-model", "--cwd": seen["cwd"]}
        self.assertEqual({k: argv[argv.index(k) + 1] for k in expected}, expected)
        self.assertEqual(seen["files"], [])
        self.assertTrue(Path(seen["cwd"]).is_relative_to(self.ws.home / "run"))
        self.assertFalse(Path(seen["cwd"]).exists())
        self.assertNotIn("发布必须保留记录", " ".join(argv))
        self.assertEqual(seen["stdin"]["evidence"], [{"id": "e1", "role": "user", "text": "发布必须保留记录"}])
        self.assertEqual(result.usage.input_tokens, 30)

    def test_response_formats_and_failure_envelopes(self):
        """
        接受纯 JSON、围栏和 JSON 行流，拒绝错误、截断、非零退出及合计超限。

        @return 无。
        """
        for mode in ("pure", "fence", "json-lines"):
            with self.subTest(mode=mode):
                self.assertEqual(self.run_fake(mode).payload, {"facts": []})
        for mode, expected in (("error", "E_PROVIDER_ENVELOPE"), ("terminal", "E_PROVIDER_ENVELOPE"),
                               ("exit", "E_PROVIDER_EXIT"), ("overflow", "E_PROVIDER_OUTPUT_LIMIT")):
            with self.subTest(mode=mode), self.assertRaises(ProviderError) as raised:
                self.run_fake(mode)
            self.assertEqual(raised.exception.code, expected)

    def test_compact_prompt_response_shapes_and_usage(self):
        """
        通过真实伪进程验证两阶段协议隔离、严格候选和可确认用量。

        @return 无。
        """
        packet = CompactPacket("p_fixture", (CompactFact(91, "a1", 42, Kind.RULE, "manual",
                                                        "合成项目约定。", "fixture-digest", 999, 1000),))
        self.provider.settings = {**self.provider.settings, "system_prompt": "本地旧阶段额外指令"}
        for mode in ("pure", "success", "no-usage", "json-lines"):
            with self.subTest(mode=mode):
                result = self.run_fake(mode, packet)
                checked = validate_compact_result(result.payload, packet)
                self.assertEqual(set(json.loads(checked.brief_json)), {"position", "architecture", "deliverables", "open_items"})
                self.assertEqual(result.usage.input_tokens if result.usage else None,
                                 None if mode in {"pure", "no-usage"} else 30)
        sent = json.loads(self.report.read_bytes())
        self.assertEqual(sent["stdin"]["facts"], [{"id": "a1", "kind": "rule", "text": "合成项目约定。",
                                                 "occurred_at": 999, "manual": True}])
        prompt = sent["argv"][sent["argv"].index("--system-prompt") + 1]
        self.assertIn("retirements", prompt)
        self.assertNotIn("本地旧阶段额外指令", prompt)
        self.assertNotIn("合成项目约定。", prompt)
        size = len(prompt.encode()) + len(json.dumps(sent["stdin"], ensure_ascii=False, sort_keys=True,
                                                     separators=(",", ":")).encode())
        self.assertEqual(self.provider.request_units(packet, self.limits), size)
        for mode, expected in (("fence", "E_CANDIDATE_INVALID"), ("duplicate", "E_CANDIDATE_INVALID"),
                               ("broken-stream", "E_PROVIDER_RESPONSE"), ("terminal", "E_PROVIDER_ENVELOPE")):
            with self.subTest(mode=mode), self.assertRaises(ProviderError) as raised:
                self.run_fake(mode, packet)
            self.assertEqual(raised.exception.code, expected)
            self.assertEqual(raised.exception.usage.output_tokens if raised.exception.usage else None,
                             2 if mode == "terminal" else None)
        result = self.run_fake("duplicate-in-envelope", packet)
        self.assertEqual(result.usage.output_tokens, 2)
        with self.assertRaises(EmemError) as invalid:
            validate_compact_result(result.payload, packet)
        self.assertEqual(invalid.exception.code, "E_CANDIDATE_INVALID")

    def test_new_project_uses_fake_provider_but_sensitive_fact_stays_local(self):
        """
        捕获两阶段真实伪进程 stdin，合格项目可外发，敏感会话正文不进入两个层级。

        @return 无。
        """
        w, con = self.ws, self.con
        source = self.source()
        clean = "发布必须核对可发送的合成证据"
        private = "发布必须核对只在本机保留的合成证据"
        secret = "fixtureonly0011223344556677"
        source.thread("outgoing-fixture-thread", text=clean + "。")
        source.thread("sensitive-fixture-thread", text=f"{private}。\napi_key={secret}")
        settings = {"provider": "qoder_cli", "external_projects": ["historical-project"],
                    "qoder_cli": {"executable": str(self.bin), "model": "fixture-model"}}
        cfg = w.configure(distill=settings)
        now = AT + 1_300_000
        scan(con, cfg, now - 2)
        scan(con, cfg, now - 1)
        env = {**w.env, "EMEM_FIXTURE_MODE": "success", "EMEM_FIXTURE_REPORT": str(self.report)}
        with patch.dict(os.environ, env, clear=True):
            first = distill(con, cfg, now, clock=lambda: now)
            self.assertEqual((first["provider_calls"], first["facts_created"], first["reasons"]), (1, 1, {"sensitive_evidence": 1}))
            evidence = json.loads(self.report.read_bytes())["stdin"]
            self.assertEqual(evidence["schema"], 1)
            self.assertIn(clean, evidence["evidence"][0]["text"])
            self.assertEqual(w.query("SELECT body,origin FROM facts"), [(private + "。", "rule_only")])

            p = con.execute("SELECT * FROM projects WHERE external_id='fixture-project'").fetchone()
            marker = "可发送的合成项目约定"
            with transaction(con):
                add_fact(con, cfg, p, Kind.RULE, marker, now)
            cfg = w.configure(distill=settings, budget={"daily_calls": 2})
            result = compact(con, cfg, now + 1, selected=p["id"], force=True, clock=lambda: now + 1)
            self.assertEqual((result["provider_calls"], result["reasons"]), (1, {"budget_exhausted": 1}))
            project = json.loads(self.report.read_bytes())["stdin"]
            self.assertEqual(project["scope"], "project")
            self.assertEqual([row["text"] for row in project["facts"]], [marker])

            cfg = w.configure(distill=settings, budget={"daily_calls": 0})
            result = compact(con, cfg, now + 2, selected=1, force=True, clock=lambda: now + 2)
            self.assertEqual((result["provider_calls"], result["retired"]), (1, 0))
            overall = json.loads(self.report.read_bytes())["stdin"]
            self.assertEqual(overall["scope"], "global")
            self.assertEqual([row["project"] for row in overall["projects"]], [p["project_key"]])
        for packet in (project, overall):
            raw = json.dumps(packet, ensure_ascii=False)
            self.assertIn(marker, raw)
            for forbidden in (private, secret, "演示工程", "fixture-project", "sensitive-fixture-thread", str(w.project)):
                self.assertNotIn(forbidden, raw)

    def test_timeout_propagates_to_child_process_group(self):
        """
        检查超时后组内子进程收到终止信号，工作目录清理。

        @return 无。
        """
        self.limits = replace(self.limits, timeout_seconds=2)
        start = time.monotonic()
        with self.assertRaises(ProviderError) as raised:
            self.run_fake("timeout")
        self.assertEqual(raised.exception.code, "E_PROVIDER_TIMEOUT")
        self.assertLess(time.monotonic() - start, 4)
        self.assertTrue(self.report.with_name("child-ready").is_file())
        self.assertTrue(self.report.with_name("terminated").is_file())
        self.assertFalse(Path(json.loads(self.report.read_bytes())["cwd"]).exists())
