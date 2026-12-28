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

from easy_memory.distillers.base import ProviderError
from easy_memory.distillers.qoder_cli import QoderCliDistiller
from easy_memory.models import Evidence, EvidencePacket
from tests.support import FIXTURES, IsolatedTest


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
        cfg, _ = self.memory(distill={"qoder_cli": {"executable": str(self.bin), "model": "fixture-model"}})
        self.provider = QoderCliDistiller(cfg.distill["qoder_cli"], cfg.home / "run")
        self.limits = replace(cfg.limits, timeout_seconds=1, max_response_bytes=4096)
        self.packet = EvidencePacket("p_fixture", (Evidence("e1", "user", "发布必须保留记录", 999),), 4)

    def run_fake(self, mode: str):
        """
        对真实适配器注入隔离环境运行一次伪供应商。

        @param mode 伪进程输出模式。
        @return 合约结果，错误由调用方断言。
        """
        environment = {**self.ws.env, "EMEM_FIXTURE_MODE": mode, "EMEM_FIXTURE_REPORT": str(self.report)}
        with patch.dict(os.environ, environment, clear=True):
            return self.provider.generate(self.packet, self.limits)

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

    def test_timeout_propagates_to_child_process_group(self):
        """
        检查超时后组内子进程收到终止信号，工作目录清理。

        @return 无。
        """
        start = time.monotonic()
        with self.assertRaises(ProviderError) as raised:
            self.run_fake("timeout")
        self.assertEqual(raised.exception.code, "E_PROVIDER_TIMEOUT")
        self.assertLess(time.monotonic() - start, 4)
        self.assertTrue(self.report.with_name("child-ready").is_file())
        self.assertTrue(self.report.with_name("terminated").is_file())
        self.assertFalse(Path(json.loads(self.report.read_bytes())["cwd"]).exists())
