"""
通过 loopback 服务核验兼容 API 的唯一请求及安全失败边界。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
import os
import secrets
import time
from unittest.mock import patch

from easy_memory.config import validate_config
from easy_memory.distill import distill
from easy_memory.distillers.base import ProviderError
from easy_memory.distillers.openai_compatible import OpenAICompatibleDistiller, build_endpoint
from easy_memory.errors import EmemError
from easy_memory.models import Evidence, EvidencePacket
from easy_memory.render import render_all
from easy_memory.scan import scan
from easy_memory.search import search
from tests.fixtures.http_stub import HTTPStub, SUCCESS
from tests.support import AT, IsolatedTest


class OpenAICompatibleTest(IsolatedTest):

    """
    不访问远端、测试请求体、认证、代理拒绝和预算前的项目授权。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def settings(self, server, **override):
        """
        生成允许访问本次 stub 的合成配置。

        @param server 本次 loopback stub。
        @param override 配置覆盖。
        @return 兼容供应商的设置。
        """
        return {"base_url": server.base, "api_key_env": "EMEM_FIXTURE_KEY", "model": "fixture-model", **override}

    def test_request_body_headers_and_exact_path(self):
        """
        在真实 HTTP 请求上验证认证头、端点、方法及不含秘密的正文。

        @return 无。
        """
        with HTTPStub() as server:
            settings = self.settings(server, extra_body={"temperature": 0.2}, output_limit_field="max_completion_tokens")
            cfg, _ = self.memory(distill={"openai_compatible": settings})
            api = OpenAICompatibleDistiller(cfg.distill["openai_compatible"])
            packet = EvidencePacket("p_fixture", (Evidence("e1", "user", "必须保留检查", 88),), 4)
            secret = secrets.token_hex(14)
            env = {**self.ws.env, "EMEM_FIXTURE_KEY": secret, "http_proxy": "http://127.0.0.1:1", "no_proxy": ""}
            with patch.dict(os.environ, env, clear=True):
                result = api.generate(packet, cfg.limits)
            self.assertEqual((result.usage.input_tokens, result.usage.output_tokens), (42, 7))
            self.assertEqual(len(server.requests), 1)
            method, path, headers, body = server.requests[0]
            self.assertEqual((method, path), ("POST", "/v1/chat/completions"))
            self.assertEqual(headers["Authorization"], "Bearer " + secret)
            self.assertEqual(headers["Content-Type"], "application/json")
            self.assertEqual((body["model"], body["stream"], body["max_completion_tokens"], body["temperature"]),
                             ("fixture-model", False, 2048, 0.2))
            self.assertNotIn("tools", body)
            self.assertNotIn(secret, json.dumps(body))
            self.assertEqual(json.loads(body["messages"][1]["content"])["evidence"][0]["id"], "e1")

    def test_no_auth_no_redirect_and_protocol_failures(self):
        """
        缺凭证不发请求；HTTP 错误、跳转、截断、超限和超时均显式失败。

        @return 无。
        """
        from dataclasses import replace

        with HTTPStub() as server:
            cfg, _ = self.memory(distill={"timeout_seconds": 1, "openai_compatible": self.settings(server)})
            api = OpenAICompatibleDistiller(cfg.distill["openai_compatible"])
            packet = EvidencePacket("p_fixture", (), 4)
            with patch.dict(os.environ, self.ws.env, clear=True), self.assertRaises(ProviderError) as no_key:
                api.generate(packet, cfg.limits)
            self.assertEqual(no_key.exception.code, "E_PROVIDER_KEY_MISSING")
            self.assertFalse(no_key.exception.sent)
            self.assertEqual(server.requests, [])
            with patch.dict(os.environ, {**self.ws.env, "EMEM_FIXTURE_KEY": secrets.token_hex(12)}, clear=True):
                cases = [(401, b"", "E_PROVIDER_AUTH"), (429, b"", "E_PROVIDER_RATE_LIMIT"),
                         (503, b"", "E_PROVIDER_HTTP"), (307, b"", "E_PROVIDER_REDIRECT"),
                         (200, b"not json", "E_PROVIDER_RESPONSE"),
                         (200, b'{"choices":[{"message":{"content":" "}}]}', "E_PROVIDER_RESPONSE"),
                         (200, b"x" * 400, "E_PROVIDER_OUTPUT_LIMIT")]
                for status, body, reason in cases:
                    server.status, server.body = status, body
                    count = len(server.requests)
                    with self.subTest(reason=reason), self.assertRaises(ProviderError) as bad:
                        api.generate(packet, replace(cfg.limits, max_response_bytes=256))
                    self.assertEqual(bad.exception.code, reason)
                    self.assertEqual(len(server.requests), count + 1)
                server.hold = True
                with self.assertRaises(ProviderError) as timed:
                    api.generate(packet, cfg.limits)
                self.assertEqual(timed.exception.code, "E_PROVIDER_TIMEOUT")

    def test_external_projects_gate_and_extra_body_admission(self):
        """
        切换供应商不等于外发授权，阻止覆盖请求控制字段和认证数据。

        @return 无。
        """
        w = self.ws
        for extra in ({"messages": []}, {"tools": []}, {"data": {"authorization": "placeholder"}}, {"max_tokens": 5}):
            with self.assertRaises(EmemError):
                validate_config(w.home, {"distill": {"openai_compatible": {"extra_body": extra}}})
        for url in ("http://example.invalid/v1", "https://example.invalid/v1?x=1", "https://user@localhost/v1"):
            with self.assertRaises(ProviderError):
                build_endpoint(url)
        with HTTPStub() as server:
            cfg, con = self.memory(distill={"provider": "openai_compatible", "openai_compatible": self.settings(server, api_key_env="")})
            self.source().thread()
            scan(con, cfg, AT + 1_300_000)
            scan(con, cfg, AT + 1_300_001)
            preview = distill(con, cfg, AT + 1_300_002, dry_run=True)
            self.assertEqual(preview["estimated_provider_calls"], 0)
            self.assertEqual(distill(con, cfg, AT + 1_300_003)["reasons"], {"project_not_authorized": 1})
            self.assertEqual(server.requests, [])
            self.assertEqual(self.ws.query("SELECT count(*) FROM usage_ledger"), [(0,)])

    def test_sync_expected_fallbacks_keep_health_and_audit_reasons(self):
        """
        本地隐私与项目策略以及单次非法候选不报警，仍保留降级原因与计费记录。

        @return 无。
        """
        w = self.ws
        w.call("init")
        source = self.source()
        at = time.time_ns() // 1_000_000 - 1_500_000
        secret = secrets.token_hex(17)
        cases = (("project_not_authorized", [], "发布必须校验白名单记录。", 0),
                 ("sensitive_evidence", ["fixture-project"], f"发布必须校验敏感记录。\napi_key={secret}", 0),
                 ("E_CANDIDATE_INVALID", ["fixture-project"], "发布必须校验原始记录。", 1))
        with HTTPStub() as server:
            response = json.loads(SUCCESS)
            response["choices"][0]["message"]["content"] = '{"facts":[{"kind":"rule","text":"无依据","evidence_ids":["e99"]}]}'
            server.body = json.dumps(response).encode()
            expected_reasons = {}
            for i, (reason, projects, text, calls) in enumerate(cases):
                with self.subTest(reason=reason):
                    source.thread(f"protected-{i}", text=text, at=at + i)
                    w.configure(distill={"provider": "openai_compatible", "external_projects": projects,
                                         "openai_compatible": self.settings(server, api_key_env="")})
                    w.call("scan")
                    sync = w.call("sync")[0]
                    self.assertFalse(sync["degraded"])
                    self.assertEqual(sync["distill"]["reasons"], {reason: 1})
                    self.assertEqual((sync["distill"]["facts_created"], sync["distill"]["provider_calls"]), (1, calls))
                    self.assertEqual(len(server.requests), calls)
                    expected_reasons[reason] = 1
                    status = w.call("status")[0]
                    self.assertEqual((status["degraded"], status["sync"]["state"], status["sync"]["error"]),
                                     (False, "healthy", None))
                    self.assertEqual(status["fallback_reasons"], expected_reasons)
                    for args in (("search", "发布"), ("projects",), ("recent",)):
                        result, raw = w.call(*args)
                        self.assertTrue(result["items"])
                        self.assertNotIn("health_warning", result)
                        self.assertNotIn(secret.encode(), raw)
        self.assertEqual(w.query("SELECT state,error_code FROM usage_ledger"), [("settled", "E_CANDIDATE_INVALID")])

    def test_sync_settles_truncated_responses_and_continues_through_render(self):
        """
        两类真实 HTTP 截断都以未知计费结算，sync 仍保存本地事实并渲染。

        @return 无。
        """
        w = self.ws
        w.call("init")
        source = self.source()
        at = time.time_ns() // 1_000_000 - 1_500_000
        with HTTPStub() as server:
            w.configure(distill={"provider": "openai_compatible", "external_projects": ["fixture-project"],
                                 "openai_compatible": self.settings(server, api_key_env="")})
            cases = ((False, SUCCESS, len(SUCCESS) + 8), (True, b"8\r\nab", None))
            for i, (chunked, body, length) in enumerate(cases, 1):
                with self.subTest(chunked=chunked):
                    server.chunked, server.body, server.declared_length = chunked, body, length
                    text = f"第 {i} 项发布检查必须保留。"
                    source.thread(f"broken-{i}", text=text, at=at + i)
                    w.call("scan")
                    reply = w.call("sync")[0]
                    self.assertTrue(reply["degraded"])
                    self.assertNotIn("error", reply["scan"])
                    self.assertEqual(reply["distill"]["reasons"], {"E_PROVIDER_RESPONSE": 1})
                    self.assertEqual(reply["distill"]["provider_calls"], 1)
                    self.assertEqual(reply["distill"]["facts_created"], 1)
                    self.assertEqual(reply["render"]["revision"], reply["render"]["rendered_revision"])
                    self.assertEqual(len(server.requests), i)
                    self.assertTrue(any(text in path.read_text() for path in (w.home / "views/projects").glob("*/INDEX.md")))
        self.assertEqual(w.query("SELECT state,error_code FROM usage_ledger ORDER BY id"), [("unknown", "E_PROVIDER_RESPONSE")] * 2)
        self.assertEqual(w.query("SELECT state FROM distill_jobs ORDER BY id"), [("fallback",)] * 2)

    def test_forged_special_path_rejects_entire_provider_batch(self):
        """
        包含一个伪造路径的 HTTP 响应不落库；确认用量仍结算，只保留本地规则。

        @return 无。
        """
        with HTTPStub() as server:
            paths = ("src／[id].tsx", "src/core.py(bak).txt", "`src/core.py copy.py`", "`src/core.py,old`",
                     "src/core.py,old", "src/core.py:old", '"src/core.py".bak', "'src/core.py'.tmp", "`src/core.py`.bak")
            cfg, con = self.memory(distill={
                "provider": "openai_compatible", "external_projects": ["fixture-project"],
                "openai_compatible": self.settings(server, api_key_env=""),
            })
            source = self.source()
            bodies = [f"方案 {i} 必须修改 src/core.py。" for i in range(len(paths))]
            for i, (body, forged) in enumerate(zip(bodies, paths)):
                with self.subTest(path=forged):
                    now = AT + 1_300_000 + i * 10
                    source.thread(f"forged-{i}", text=body)
                    scan(con, cfg, now)
                    self.assertEqual(scan(con, cfg, now + 1)["queued"], 1)
                    response = json.loads(SUCCESS)
                    response["choices"][0]["message"]["content"] = json.dumps({"facts": [
                        {"kind": "rule", "text": "必须更新 src/core.py", "evidence_ids": ["e1"]},
                        {"kind": "rule", "text": "必须核对 src/core.py 与 " + forged, "evidence_ids": ["e1"]},
                    ]})
                    server.body = json.dumps(response).encode()
                    result = distill(con, cfg, now + 2, clock=lambda: now + 2)
                    self.assertEqual(len(server.requests), i + 1)
                    self.assertEqual((result["fallback"], result["reasons"]), (1, {"E_CANDIDATE_INVALID": 1}))
        self.assertEqual(self.ws.query("SELECT body,origin FROM facts ORDER BY body"),
                         [(body, "rule_only") for body in bodies])
        self.assertEqual(self.ws.query("SELECT state,used_in,used_out,error_code FROM usage_ledger"),
                         [("settled", 42, 7, "E_CANDIDATE_INVALID")] * len(paths))
        status = self.ws.call("status")[0]
        self.assertEqual(status["fallback_reasons"], {"E_CANDIDATE_INVALID": len(paths)})
        self.assertEqual(status["circuit"], {"open": False, "failures": 0, "until": None})

    def test_provider_accepts_supported_paths_with_chinese_punctuation_and_quotes(self):
        """
        证据落库后仍保留中文句读、特殊文件名和 Markdown 路径，合法候选正常入库。

        @return 无。
        """
        cases = (
            ("必须修改 src/core.py，并运行测试。", "必须修改 src/core.py"),
            ("必须修改 `src/core.py copy.py`。", "必须修改 `src/core.py copy.py`"),
            ("Codex 高档须按 [文档.md](~/Documents/dev-spec/文档.md) 核对实付及实收。",
             "用 Codex（gpt-6.3-astra / high）按 ~/Documents/dev-spec/文档.md 核对实付/实收"),
        )
        with HTTPStub() as server:
            cfg, con = self.memory(distill={"provider": "openai_compatible", "external_projects": ["fixture-project"],
                                           "openai_compatible": self.settings(server, api_key_env="")})
            source = self.source()
            for i, (evidence, candidate) in enumerate(cases):
                with self.subTest(evidence=evidence):
                    now = AT + 1_300_000 + i * 10
                    source.thread(f"supported-{i}", text=evidence, at=AT + i)
                    scan(con, cfg, now)
                    self.assertEqual(scan(con, cfg, now + 1)["queued"], 1)
                    response = json.loads(SUCCESS)
                    response["choices"][0]["message"]["content"] = json.dumps({"facts": [
                        {"kind": "rule", "text": candidate, "evidence_ids": ["e1"]},
                    ]})
                    server.body = json.dumps(response).encode()
                    result = distill(con, cfg, now + 2, clock=lambda: now + 2)
                    self.assertEqual((result["provider_calls"], result["facts_created"], result["reasons"]), (1, 1, {}))
                    self.assertEqual(len(server.requests), i + 1)
                    packet = json.loads(server.requests[-1][3]["messages"][1]["content"])
                    self.assertEqual(packet["evidence"][0]["text"], evidence)

        self.assertCountEqual(self.ws.query("SELECT body,origin,status FROM facts"),
                              [(candidate, "openai_compatible", "active") for _, candidate in cases])

    def test_wider_defaults_keep_clean_evidence_and_twelve_candidates(self):
        """
        超过旧输入上限的真人证据仍完整外发，代码块和长日志清洗后不占额度。

        @return 无。
        """
        with HTTPStub() as server:
            cfg, con = self.memory(distill={"provider": "openai_compatible", "external_projects": ["fixture-project"],
                                           "openai_compatible": self.settings(server, api_key_env="")})
            fixture = self.source()
            thread = "large-clean-packet"
            texts = [f"结算模块第 {i} 项决定采用 `src/core.py`，" + "核对使用边界。" * 40 for i in range(10)]
            noise = "\n```\n" + "fixture-code-line\n" * 150 + "```\n"
            noise += "2026-01-01 00:00:00 INFO fixture-log-line\n" * 160
            run = fixture.thread(thread, text=texts[0] + noise)
            for i, text in enumerate(texts[1:], 1):
                fixture.message(f"review-{i}", thread, run, AT - 2, text)
            now = AT + 1_300_000
            scan(con, cfg, now)
            self.assertEqual(scan(con, cfg, now + 1)["queued"], 1)
            candidates = [f"结算模块第 {i} 项采用 `src/core.py`，" + "需保留对账记录。" * (1 if i else 25)
                          for i in range(12)]
            self.assertGreater(len(candidates[0].encode()), 320)
            response = json.loads(SUCCESS)
            response["choices"][0]["message"]["content"] = json.dumps({"facts": [
                {"kind": "decision", "text": text, "evidence_ids": ["e1"]} for text in candidates
            ]}, ensure_ascii=False)
            server.body = json.dumps(response).encode()
            result = distill(con, cfg, now + 2, clock=lambda: now + 2)
            self.assertEqual((result["provider_calls"], result["facts_created"], result["reasons"]), (1, 12, {}))
            request, = [entry[3] for entry in server.requests]
            packet = json.loads(request["messages"][1]["content"])
            self.assertEqual((packet["max_candidates"], request["max_tokens"]), (12, 2048))
            self.assertCountEqual([e["text"] for e in packet["evidence"] if e["role"] == "user"], texts)
            prompt = request["messages"][0]["content"]
            for wording in ("800 UTF-8 字节", "中文", "路径字面量", "严格 JSON", "当前证据包的编号"):
                self.assertIn(wording, prompt)
            self.assertNotIn("fixture-code-line", request["messages"][1]["content"])
            self.assertNotIn("fixture-log-line", request["messages"][1]["content"])
            reserved, = self.ws.query("SELECT reserved_in,reserved_out FROM usage_ledger")
            self.assertGreater(reserved[0], 6000)
            self.assertLessEqual(reserved[0], 12000)
            self.assertEqual(reserved[1], 2048)
            self.assertCountEqual(self.ws.query("SELECT body FROM facts"), [(text,) for text in candidates])

    def test_symlink_path_exclusions_reach_preview_execution_search_and_views(self):
        """
        精确与 glob 链接别名覆盖已登记的项目，尚未重扫也不能外发。

        @return 无。
        """
        w = self.ws
        cfg, con = self.memory()
        fixture = self.source()
        remembered = "必须保留别名回归记录。"
        fixture.thread("remembered", text=remembered)
        now = AT + 1_300_000
        scan(con, cfg, now)
        scan(con, cfg, now + 1)
        self.assertEqual(distill(con, cfg, now + 2, clock=lambda: now + 2)["facts_created"], 1)
        render_all(con, cfg, now + 3)
        index, = (w.home / "views/projects").glob("*/INDEX.md")
        self.assertIn(remembered, index.read_text())
        fixture.thread("queued", at=AT + 10)
        scan(con, cfg, now + 4)
        self.assertEqual(scan(con, cfg, now + 5)["queued"], 1)
        alias, prefix = w.root / "alias", w.root / "root-alias"
        alias.symlink_to(w.project, target_is_directory=True)
        prefix.symlink_to(w.project.parent, target_is_directory=True)
        with HTTPStub() as server:
            distill_settings = {"provider": "openai_compatible", "external_projects": ["fixture-project"],
                                "openai_compatible": self.settings(server, api_key_env="")}
            allowed = w.configure(distill=distill_settings)
            self.assertEqual(distill(con, allowed, now + 6, dry_run=True)["estimated_provider_calls"], 1)
            for pattern in (str(alias), str(prefix / "proj?ct")):
                with self.subTest(pattern=pattern):
                    excluded = w.configure(source={"ignore_projects": ["path:" + pattern]}, distill=distill_settings)
                    before = w.snapshot()
                    preview = distill(con, excluded, now + 6, dry_run=True)
                    self.assertEqual(preview["estimated_provider_calls"], 0)
                    self.assertEqual(preview["reasons"], {"project_excluded": 1})
                    self.assertEqual(w.snapshot(), before)
                    self.assertEqual(search(con, excluded, "别名回归", now + 6)["items"], [])
                    render_all(con, excluded, now + 6)
                    self.assertFalse(index.exists())
                    render_all(con, allowed, now + 6)
                    self.assertTrue(index.is_file())
            result = distill(con, excluded, now + 7, clock=lambda: now + 7)
            self.assertEqual((result["obsolete"], result["reasons"]), (1, {"project_excluded": 1}))
            self.assertEqual(server.requests, [])
            self.assertEqual(scan(con, excluded, now + 8)["skipped"], {"ignored_project": 1})
        self.assertEqual(w.query("SELECT enabled FROM projects WHERE external_id='fixture-project'"), [(0,)])
        self.assertEqual(w.query("SELECT count(*) FROM usage_ledger"), [(0,)])

    def test_case_aliases_block_scan_preview_and_execution_on_same_volume(self):
        """
        仅在同卷确认为大小写别名时折叠 glob 大小写；识别精确路径和子树。

        @return 无。
        """
        w = self.ws
        cfg, con = self.memory()
        canonical = w.project / "nested-app"
        canonical.mkdir()
        alias = w.project.with_name(w.project.name.upper())
        insensitive = alias.exists() and alias.samefile(w.project)
        source = self.source()
        source.add_project("case-fixture", alias / canonical.name if insensitive else canonical)
        source.thread("case-thread", project="case-fixture")
        now = AT + 1_300_000
        scan(con, cfg, now)
        self.assertEqual(scan(con, cfg, now + 1)["queued"], 1)
        with HTTPStub() as server:
            distill_settings = {"provider": "openai_compatible", "external_projects": ["case-fixture"],
                                "openai_compatible": self.settings(server, api_key_env="")}
            cases = ((canonical, True), (w.project, True),
                     (w.project / "NESTED-?PP", insensitive), (alias / "NESTED-?PP", insensitive))
            for pattern, excluded in cases:
                with self.subTest(pattern=pattern.name, insensitive=insensitive):
                    config = w.configure(source={"ignore_projects": ["path:" + str(pattern)]}, distill=distill_settings)
                    before = w.snapshot()
                    preview = distill(con, config, now + 2, dry_run=True)
                    self.assertEqual(preview["estimated_provider_calls"], 0 if excluded else 1)
                    self.assertEqual(preview["reasons"], {"project_excluded": 1} if excluded else {})
                    self.assertEqual(w.snapshot(), before)
            blocked = cases[-1][0] if insensitive else canonical
            config = w.configure(source={"ignore_projects": ["path:" + str(blocked)]}, distill=distill_settings)
            result = distill(con, config, now + 3, clock=lambda: now + 3)
            self.assertEqual((result["obsolete"], result["reasons"]), (1, {"project_excluded": 1}))
            for tick in (now + 4, now + 5):
                scanning = scan(con, config, tick)
                self.assertEqual(scanning["queued"], 0)
                self.assertEqual(scanning["skipped"], {"ignored_project": 1})
            self.assertEqual(server.requests, [])
        self.assertEqual(w.query("SELECT enabled FROM projects WHERE external_id='case-fixture'"), [(0,)])
        self.assertEqual(w.query("SELECT count(*) FROM usage_ledger"), [(0,)])
