"""
通过实际伪进程验证 Qoder 无头协议、响应和终止边界。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
import os
import sys
import time
from dataclasses import replace
from itertools import product
from pathlib import Path
from unittest.mock import patch

from easy_memory.compact import compact
from easy_memory.database import transaction
from easy_memory.distill import distill
from easy_memory.distillers.base import ProviderError
from easy_memory.distillers.qoder_cli import QoderCliDistiller, parse_result
from easy_memory.errors import EmemError
from easy_memory.facts import add_fact
from easy_memory.models import CompactFact, CompactPacket, Evidence, EvidencePacket, Kind
from easy_memory.scan import scan
from easy_memory.util import now_ms
from easy_memory.validation import validate_candidates, validate_compact_result
from tests.support import AT, FIXTURES, IsolatedTest

NON_BOOLEAN_FLAGS = ({"is_error": 1}, {"is_error": "true"}, {"truncated": "true"})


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
        self.bin.write_bytes(f"#!{sys.executable} -B\n".encode() + (FIXTURES / "fake_qoder.py").read_bytes())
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
                    "--max-output-tokens": "8192", "--model": "fixture-model", "--cwd": seen["cwd"]}
        self.assertEqual({k: argv[argv.index(k) + 1] for k in expected}, expected)
        self.assertEqual(seen["files"], [])
        self.assertTrue(Path(seen["cwd"]).is_relative_to(self.ws.home / "run"))
        self.assertFalse(Path(seen["cwd"]).exists())
        self.assertNotIn("发布必须保留记录", " ".join(argv))
        self.assertEqual(seen["stdin"]["evidence"], [{"id": "e1", "role": "user", "text": "发布必须保留记录"}])
        self.assertEqual(result.usage.input_tokens, 30)

    def test_stage_models_and_exit_fallback_use_exact_qoder_argv(self):
        """
        两阶段真实启动伪 Qoder，首选非零退出时仅补发指定的备选，原模型字符不变。

        @return 无。
        """
        w = self.ws
        distill_primary, distill_fallback = "TestD（A）", "TestD（b）"
        compact_primary, compact_fallback = "TestC（C）", "TestC（d）"
        cfg = w.configure(distill={"provider": "qoder_cli", "qoder_cli": {
            "executable": str(self.bin), "distill_model": distill_primary, "distill_fallback_model": distill_fallback,
            "compact_model": compact_primary, "compact_fallback_model": compact_fallback}})
        self.source().thread("argv-fallback", at=AT)
        at = AT + 1_500_000
        scan(self.con, cfg, at - 2)
        self.assertEqual(scan(self.con, cfg, at - 1)["queued"], 1)
        environment = {**w.env, "EMEM_FIXTURE_REPORT": str(self.report)}
        with patch.dict(os.environ, {**environment, "EMEM_FIXTURE_MODE": f"exit-model:{distill_primary}"}, clear=True):
            report = distill(self.con, cfg, at, clock=lambda: at)
        self.assertEqual((report["done"], report["fallback"], report["provider_calls"], report["reasons"]), (1, 0, 2, {}))
        argv = json.loads(self.report.read_bytes())["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], distill_fallback)

        with transaction(self.con):
            scope = self.con.execute("SELECT * FROM projects WHERE id=1").fetchone()
            add_fact(self.con, cfg, scope, Kind.RULE, "发布前核对 Qoder 合成归并记录。", at)
        with patch.dict(os.environ, {**environment, "EMEM_FIXTURE_MODE": f"exit-model:{compact_primary}"}, clear=True):
            report = compact(self.con, cfg, at, selected=1, force=True, clock=lambda: at)
        self.assertEqual((report["items"][0]["action"], report["fallback"], report["provider_calls"], report["degraded"]),
                         ("external", 0, 2, False))
        argv = json.loads(self.report.read_bytes())["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], compact_fallback)
        self.assertEqual(w.query("SELECT model,state,used_in,used_out,error_code FROM usage_ledger ORDER BY id"), [
            (distill_primary, "unknown", None, None, "E_PROVIDER_EXIT"), (distill_fallback, "settled", 30, 2, None),
            (compact_primary, "unknown", None, None, "E_PROVIDER_EXIT"), (compact_fallback, "settled", 30, 2, None)])
        self.assertEqual(w.query("SELECT count(DISTINCT job_id) FROM usage_ledger"), [(1,)])

    def test_response_formats_and_failure_envelopes(self):
        """
        接受纯 JSON、围栏和 JSON 行流，拒绝错误、截断、非零退出及合计超限。

        @return 无。
        """
        for mode in ("pure", "fence", "json-lines", "fence-in-envelope"):
            with self.subTest(mode=mode):
                self.assertEqual(validate_candidates(self.run_fake(mode).payload, self.packet), ())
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
        for mode in ("pure", "fence", "success", "no-usage", "json-lines", "fence-in-envelope"):
            with self.subTest(mode=mode):
                result = self.run_fake(mode, packet)
                checked = validate_compact_result(result.payload, packet)
                self.assertEqual(set(json.loads(checked.brief_json)), {"position", "architecture", "deliverables", "open_items"})
                self.assertEqual(result.usage.input_tokens if result.usage else None,
                                 None if mode in {"pure", "fence", "no-usage"} else 30)
        sent = json.loads(self.report.read_bytes())
        self.assertEqual(sent["stdin"]["facts"], [{"id": "a1", "kind": "rule", "text": "合成项目约定。",
                                                 "occurred_at": 999, "manual": True}])
        prompt = sent["argv"][sent["argv"].index("--system-prompt") + 1]
        self.assertIn("retirements", prompt)
        for instruction in ("长期用户画像与项目索引地图", "定位、阶段和核心关键词", "同一 summary 内按独立议题换行",
                            "项目技术实现方案、表名、开关名、单号、提交 hash、日志及具体参数数值"):
            self.assertIn(instruction, prompt)
        self.assertNotIn("本地旧阶段额外指令", prompt)
        self.assertNotIn("合成项目约定。", prompt)
        size = len(prompt.encode()) + len(json.dumps(sent["stdin"], ensure_ascii=False, sort_keys=True,
                                                     separators=(",", ":")).encode())
        self.assertEqual(self.provider.request_units(packet, self.limits), size)
        for mode, expected in (("broken-stream", "E_PROVIDER_RESPONSE"), ("terminal", "E_PROVIDER_ENVELOPE")):
            for source in (self.packet, packet):
                with self.subTest(mode=mode, scope=type(source).__name__), self.assertRaises(ProviderError) as raised:
                    self.run_fake(mode, source)
                self.assertEqual(raised.exception.code, expected)
                self.assertEqual(raised.exception.usage.output_tokens if raised.exception.usage else None,
                                 2 if mode == "terminal" else None)
        for mode in ("duplicate", "duplicate-in-envelope"):
            for source, validator in ((self.packet, validate_candidates), (packet, validate_compact_result)):
                result = self.run_fake(mode, source)
                self.assertEqual(result.usage.output_tokens if result.usage else None,
                                 2 if mode == "duplicate-in-envelope" else None)
                with self.assertRaises(EmemError) as invalid:
                    validator(result.payload, source)
                self.assertEqual((invalid.exception.code, invalid.exception.details["reason"]),
                                 ("E_CANDIDATE_INVALID", "json_invalid"))

    def raw_environment(self, text: str, *, fenced: bool = False) -> dict:
        """
        只让伪进程返回固定合成文本，并记录本次实际输入。

        @param text 合成 stdout 正文。
        @param fenced 是否包一层带 CRLF 的 JSON 围栏。
        @return 伪进程专属环境覆盖。
        """
        return {"EMEM_FIXTURE_MODE": "raw", "EMEM_FIXTURE_REPORT": str(self.report),
                "EMEM_FIXTURE_RESPONSE": f"```JSON\r\n{text}\r\n```" if fenced else text}

    def test_bare_failure_flags_override_candidate_keys_in_both_formats(self):
        """
        两阶段裸对象的运输布尔标志只允许缺省或显式 False，无害扩展仍允许。

        @return 无。
        """
        failures = (*({key: flag} for key, flag in product(("is_error", "truncated"), (True, 1, 0, "true", "false", None))),
                    {"error_code": "fixture-error"}, {"error_code": None}, {"error": "fixture-error"},
                    {"errors": ["fixture-error"]}, {"type": "error"},
                    *({key: "max_tokens"} for key in ("stop_reason", "finish_reason", "terminal_reason")))
        brief = dict.fromkeys(("position", "architecture", "deliverables", "open_items"), "合成正文")
        for body in ({"facts": []}, {"retirements": [], "brief": brief}):
            for fenced in (False, True):
                plain = {**body, "type": "extension", "is_error": False, "truncated": False,
                         "error": None, "errors": [], "stop_reason": "stop",
                         "usage": {"input_tokens": 30, "output_tokens": 2}}
                raw = self.raw_environment(json.dumps(plain), fenced=fenced)["EMEM_FIXTURE_RESPONSE"]
                response = parse_result(raw.encode(), "fixture-model")
                self.assertEqual((response.payload, response.usage), (plain, None))
                for flag in failures:
                    with self.subTest(stage=tuple(body), fenced=fenced, flag=flag):
                        raw = self.raw_environment(json.dumps({**plain, **flag}), fenced=fenced)["EMEM_FIXTURE_RESPONSE"]
                        with self.assertRaises(ProviderError) as failed:
                            parse_result(raw.encode(), "fixture-model")
                        self.assertEqual((failed.exception.code, failed.exception.usage), ("E_PROVIDER_RESPONSE", None))

    def test_broken_candidate_documents_do_not_depend_on_root_field_order(self):
        """
        重复键、非有限数、截断、缺逗号和多文档均由严格候选解析拒绝，不受根键顺序影响。

        @return 无。
        """
        compact_packet = CompactPacket("p_fixture")
        cases = ((self.packet, '"facts":[]', '', validate_candidates),
                 (compact_packet, '"brief":{"type":"result"}', ',"retirements":[]', validate_compact_result),
                 (compact_packet, '"retirements":[]', '', validate_compact_result))
        extension = '"type":"extension"'
        for packet, core, rest, validator in cases:
            for members in ((extension, core), (core, extension)):
                document = "{" + ",".join(members) + rest + ',"schema":1,"note":[\n{"type":"error","truncated":true}\n]}'
                invalid = (document[:-1] + "," + core + "}", document[:-1] + ',"score":NaN}',
                           document[:-1] + ',"score":1e309}', document[:-1] + ",}", document[:-1],
                           document.replace(core, core.partition(":")[0], 1), "{" + " ".join(members) + "}",
                           document[:-1] + ',"label":"type":"result"}', document + document, document + "\n" + document)
                for text in invalid:
                    for fenced in (False, True):
                        with self.subTest(stage=type(packet).__name__, raw=text, fenced=fenced):
                            raw = self.raw_environment(text, fenced=fenced)["EMEM_FIXTURE_RESPONSE"]
                            response = parse_result(raw.encode(), "fixture-model")
                            self.assertEqual(response.payload, raw)
                            with self.assertRaises(EmemError) as rejected:
                                validator(response.payload, packet)
                            self.assertEqual((rejected.exception.code, rejected.exception.details["reason"]),
                                             ("E_CANDIDATE_INVALID", "json_invalid"))

    def test_broken_transport_is_not_reclassified_or_rescued(self):
        """
        明确的运输信封与破损事件流不交给候选校验，也不抢救其中合法结果。

        @return 无。
        """
        final = '{"type":"result","subtype":"success","is_error":false,"result":{"facts":[]}}'
        stream = '{"info":"fixture","type":"system"}\n'
        cases = ('{"schema":1,"type":"result","result":', stream + '{"type":"result"',
                 '{"note":,"type":"error","facts":[]}', '{"schema":1,"is_error":true,"facts":[',
                 '{"facts":[] "type":"result","result":', '{"facts":[] "type":"error"}',
                 '{"facts":[] "is_error":1}', '{"brief":{} "truncated":null}',
                 stream + '{"type":"error"}\n' + final, final + "\n" + stream,
                 '{"type":"system","truncated":true}\n' + final,
                 '{"type":"extension","facts":[]}\n' + final,
                 '```json\n{"schema":1,"type":"error","message":\n```',
                 f"```json\n{stream}{final}\n```")
        for raw in cases:
            with self.subTest(raw=raw), self.assertRaises(ProviderError) as failed:
                parse_result(raw.encode(), "fixture-model")
            self.assertEqual((failed.exception.code, failed.exception.usage), ("E_PROVIDER_RESPONSE", None))

    def test_failed_bare_distill_replies_cannot_create_facts(self):
        """
        伪进程返回带实发证据的候选，真值或非布尔运输标志在两种格式下都不得写入事实。

        @return 无。
        """
        w, con = self.ws, self.con
        cfg = w.configure(distill={"provider": "qoder_cli", "qoder_cli": {"executable": str(self.bin)}},
                          budget={"failure_threshold": 10})
        source = self.source()
        for i, (flag, fenced) in enumerate(product(({"is_error": True}, *NON_BOOLEAN_FLAGS), (False, True))):
            with self.subTest(flag=flag, fenced=fenced):
                raw = json.dumps({"facts": [{"kind": "decision", "text": f"已采用合成选项 {i}。", "evidence_ids": ["e1"]}],
                                  **flag})
                source.thread(f"failed-fact-{i}", at=AT + i, text="请看合成材料。")
                at = AT + 1_300_000 + i * 100
                scan(con, cfg, at - 2)
                self.assertEqual(scan(con, cfg, at - 1)["queued"], 1)
                with patch.dict(os.environ, {**w.env, **self.raw_environment(raw, fenced=fenced)}, clear=True):
                    report = distill(con, cfg, at, clock=lambda: at)
                sent = json.loads(self.report.read_bytes())["stdin"]
                self.assertEqual([(item["id"], item["role"]) for item in sent["evidence"]][:1], [("e1", "user")])
                self.assertEqual((report["provider_calls"], report["facts_created"], report["reasons"]),
                                 (1, 0, {"E_PROVIDER_RESPONSE": 1}))
                self.assertEqual(w.query("SELECT body FROM facts"), [])

    def test_failed_bare_compact_replies_cannot_retire_facts(self):
        """
        真值或非布尔运输标志不得提交实发包中的合格替代关系，两种格式均保留活动事实。

        @return 无。
        """
        w, con = self.ws, self.con
        source = self.source()
        brief = dict.fromkeys(("position", "architecture", "deliverables", "open_items"), "正式合成正文")
        for i, (flag, fenced) in enumerate(product(({"truncated": True}, *NON_BOOLEAN_FLAGS), (False, True))):
            with self.subTest(flag=flag, fenced=fenced):
                raw = json.dumps({"retirements": [{"old_id": "a5", "replaced_by": "a1"}], "brief": brief, **flag})
                project = f"failed-compact-{i}"
                root = w.root / project
                root.mkdir()
                source.add_project(project, root)
                at = AT + i * 86_400_000
                for j in range(5):
                    source.thread(f"source-compact-{i}-{j}", at=at + j, project=project,
                                  text=f"发布必须核对合成材料 {i}-{j}。")
                now = at + 1_300_000
                local = w.configure()
                scan(con, local, now - 3)
                scan(con, local, now - 2)
                self.assertEqual(distill(con, local, now - 1, clock=lambda: now - 1)["facts_created"], 5)
                (pid,), = w.query("SELECT id FROM projects WHERE external_id=?", (project,))
                cfg = w.configure(distill={"provider": "qoder_cli", "qoder_cli": {"executable": str(self.bin)}},
                                  budget={"daily_calls": 1})
                with patch.dict(os.environ, {**w.env, **self.raw_environment(raw, fenced=fenced)}, clear=True):
                    report = compact(con, cfg, now, selected=pid, force=True, clock=lambda: now)
                sent = json.loads(self.report.read_bytes())["stdin"]
                times = {fact["id"]: fact["occurred_at"] for fact in sent["facts"]}
                self.assertEqual((sent["scope"], sent["max_retirements"], len(times)), ("project", 1, 5))
                self.assertLess(times["a5"], times["a1"])
                item = report["items"][0]
                self.assertEqual((item["reason"], item["provider_calls"], report["retired"]), ("E_PROVIDER_RESPONSE", 1, 0))
                self.assertEqual(w.query("SELECT old_id FROM fact_retirements"), [])
                self.assertEqual(w.query("SELECT status,count(*) FROM facts WHERE project_id=? GROUP BY status", (pid,)),
                                 [("active", 5)])

    def test_ordered_malformed_candidates_do_not_open_circuit_in_cli(self):
        """
        扩展字段前置的重复键候选不会打开真实 CLI 的熔断。

        @return 无。
        """
        self.assert_candidate_errors_do_not_open_circuit('{"schema":1,"facts":[],"facts":[]}')

    def test_missing_comma_candidates_do_not_open_circuit_in_cli(self):
        """
        扩展字段与候选键之间缺逗号时，连续失败不能被计为供应商故障。

        @return 无。
        """
        self.assert_candidate_errors_do_not_open_circuit('{"type":"extension" "facts":[]}')

    def assert_candidate_errors_do_not_open_circuit(self, raw: str):
        """
        真实 CLI 的连续四笔候选错误都应发出并记入过滤账本，不累计供应商熔断。

        @param raw 伪供应商连续返回的损坏候选原文。
        @return 无。
        """
        w = self.ws
        source = self.source()
        at = now_ms() - 1_300_000
        for i in range(4):
            source.thread(f"candidate-failure-{i}", at=at + i, text="请看合成材料。")
        w.configure(distill={"provider": "qoder_cli", "qoder_cli": {"executable": str(self.bin)}})
        w.call("scan")
        sync, _ = w.call("sync", env=self.raw_environment(raw))
        self.assertFalse(sync["degraded"])
        result = sync["distill"]
        self.assertEqual((result["selected"], result["provider_calls"], result["fallback"]), (4, 4, 4))
        self.assertEqual(result["reasons"].get("circuit_open", 0), 0)
        self.assertEqual(result["reasons"], {"E_CANDIDATE_INVALID": 4})
        self.assertEqual(result["filtered_reasons"], {"json_invalid": 4})
        status, _ = w.call("status")
        self.assertEqual((status["degraded"], status["circuit"]["open"], status["circuit"]["failures"]), (False, False, 0))
        self.assertEqual(w.query("SELECT state,error_code FROM usage_ledger ORDER BY id"),
                         [("unknown", "E_CANDIDATE_INVALID:json_invalid")] * 4)

    def test_default_transport_carries_a_full_project_brief(self):
        """
        默认响应上限可容纳 20 KB 正文的双重 JSON 转义，原有小上限仍会阻止超量。

        @return 无。
        """
        from easy_memory.models import Limits

        packet = CompactPacket("p_fixture")
        with self.assertRaises(ProviderError) as constrained:
            self.run_fake("large-project", packet)
        self.assertEqual(constrained.exception.code, "E_PROVIDER_OUTPUT_LIMIT")
        self.limits = Limits()
        response = self.run_fake("large-project", packet)
        result = validate_compact_result(response.payload, packet)
        self.assertEqual((len(result.brief_json.encode()), result.limited, response.usage.output_tokens), (20000, False, 2))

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
