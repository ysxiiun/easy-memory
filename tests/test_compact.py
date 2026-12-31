"""
通过确定时钟、真实 SQLite 和隔离供应商验证 Stage 2 的节奏、协议与事务。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote, quote_plus

from easy_memory.budget import BudgetManager
from easy_memory.compact import compact
from easy_memory.database import connect_write, transaction
from easy_memory.distill import distill
from easy_memory.distillers.openai_compatible import OpenAICompatibleDistiller
from easy_memory.errors import EmemError
from easy_memory.facts import add_fact, register_project
from easy_memory.models import CompactFact, CompactPacket, CompactProject, Kind, ProjectRef
from easy_memory.render import render_all
from easy_memory.scan import scan
from easy_memory.sources.t3_sqlite import T3SQLiteAdapter
from easy_memory.util import now_ms
from easy_memory.validation import validate_compact_result
from tests.fixtures.http_stub import HTTPStub
from tests.support import AT, FIXTURES, IsolatedTest, T3Fixture, TemporaryWorkspace, t3_time
from tests.test_budget import job

DAY = 86_400_000
TICK = AT + 1_300_010
PROJECT_BODY = {"position": "项目正文", "architecture": "已核实架构", "deliverables": "已核实结果", "open_items": "暂无可核实记录"}


def completion(content, *, usage=(42, 7)):
    """
    组装合成的兼容 API 响应；字符串可模拟模型协议错误。

    @param content 已准备的候选对象或原始候选字符串。
    @param usage 独立输入输出计量；None 表示无法确认。
    @return UTF-8 HTTP 响应正文。
    """
    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    packet = {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": text}}]}
    if usage is not None:
        packet["usage"] = dict(zip(("prompt_tokens", "completion_tokens"), usage))
    return json.dumps(packet).encode()


def request_body(payload):
    """
    从伪服务收到的消息中解析可检验的实际整理包。

    @param payload HTTP 收到的完整 JSON 请求。
    @return 实际发送的用户消息正文。
    """
    return json.loads(payload["messages"][1]["content"])


def candidate(packet, retirements=()):
    """
    按当前匿名 key 构造独立合约响应，不从生产校验器生成预期。

    @param packet 供应商在本轮收到的包。
    @param retirements 可选的明确替代关系。
    @return 固定测试简报及引用。
    """
    body = PROJECT_BODY if packet["scope"] == "project" else {
        "preferences": "\n".join(f["text"] for f in packet["facts"]) or "暂无可核实记录。", "workstreams": [
            {"project": p["project"], "summary": "合成主线"} for p in packet["projects"]],
    }
    return {"retirements": list(retirements), "brief": body}


def valid_response(payload):
    """
    为收到的项目和全局请求返回各自的合约响应。

    @param payload 本机伪服务收到的完整请求。
    @return 完整兼容 API 响应字节。
    """
    return completion(candidate(request_body(payload)))


class CompactTest(IsolatedTest):

    """
    仅从合成来源、本机手工事实或 loopback 响应注入可控数据。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def external(self, server, *, budget=None, **options):
        """
        启用本次隔离的 loopback 供应商。

        @param server 隔离 HTTP 服务。
        @param budget 可选预算覆盖。
        @param options 蒸馏容量或其他静态配置。
        @return 解析后的隔离 Home 配置。
        """
        return self.ws.configure(distill={"provider": "openai_compatible",
                                 "openai_compatible": {"base_url": server.base, "model": "fixture-model"}, **options},
                                 budget=budget or {})

    def project(self, con, label):
        """
        创建能通过本机身份复核的项目根。

        @param con 当前测试写连接。
        @param label 独立合成项目名及 ID 后缀。
        @return 已登记的内部项目行。
        """
        root = self.ws.project / label
        root.mkdir()
        pid = register_project(con, ProjectRef("manual", "src-" + label, "合成工程" + label, root))
        return con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()

    def add(self, con, cfg, project, *texts, at=TICK, kind=Kind.RULE, expiry=None):
        """
        走实际人工写入路径，支持同一毫秒新增或可控过期。

        @param con 已初始化 SQLite 连接。
        @param cfg 当前隔离配置。
        @param project 目标项目行。
        @param texts 独立的事实正文。
        @param at UTC 毫秒。
        @param kind 人工事实类型。
        @param expiry 可选到期时间。
        @return 新事实公开 ID 列表。
        """
        with transaction(con):
            return [add_fact(con, cfg, project, kind, text, at, expiry)["public_id"] for text in texts]

    def run_compact(self, con, cfg, at=TICK, **options):
        """
        在统一观察时点执行真实整理器。

        @param con 当前隔离连接。
        @param cfg 当前有效配置。
        @param at 判定和提交时点。
        @param options 整理作用域及预演或强制参数。
        @return 整理阶段结果。
        """
        return compact(con, cfg, at, clock=lambda: at, **options)

    def record_source(self, con, cfg, source, texts):
        """
        用同一线程的独立真人输入生成活动规则事实。

        @param con 当前隔离 SQLite 连接。
        @param cfg 默认本地规则配置。
        @param source 伪造 T3 投影写入器。
        @param texts 一轮中依次给出的独立规则。
        @return 从来源登记出的项目行。
        """
        thread = "synthetic-thread"
        run = source.thread(thread, text=texts[0])
        for i, text in enumerate(texts[1:], 1):
            source.message(f"synthetic-message-{i}", thread, run, AT - 2, text)
        scan(con, cfg, TICK - 3)
        scan(con, cfg, TICK - 2)
        report = distill(con, cfg, TICK - 1, clock=lambda: TICK - 1)
        self.assertEqual(report["facts_created"], len(texts))
        return con.execute("SELECT * FROM projects WHERE external_id='fixture-project'").fetchone()

    def test_b0_01_revoked_stage_one_batch_settles_only_sent_request(self):
        """
        首个真实请求期间收回授权并排除该项目，后续项目只能本地蒸馏。

        @return 无。
        """
        w = self.ws
        self.memory()
        source = self.source()
        sibling = w.root / "still-local"
        sibling.mkdir()
        source.add_project("still-local", sibling)
        at = now_ms() - 1_500_000
        hidden = "发布必须核对即将撤权的记录。"
        local = "发布必须保留仍允许本地处理的记录。"
        source.thread("latest", at=at + 1000, text=hidden)
        source.thread("earlier", at=at, text=local, project="still-local")
        w.call("scan")
        self.assertEqual(w.call("scan")[0]["queued"], 2)

        with HTTPStub() as server:
            self.external(server)

            def revoke(payload):
                """
                在收到真实请求后写入临时 Home 的新授权，再返回合格候选与实际用量。

                @param payload 本次实际到达的合成请求。
                @return 完整假供应商响应。
                """
                first = request_body(payload)["evidence"][0]["id"]
                w.configure(distill={"provider": "rule_only"}, source={"ignore_projects": ["id:fixture-project"]})
                return completion({"facts": [{"kind": "rule", "text": "模型候选不应提交。", "evidence_ids": [first]}]},
                                  usage=(53, 11))

            server.respond = revoke
            result, _ = w.call("distill")
            self.assertEqual((result["selected"], result["provider_calls"], len(server.requests)), (2, 1, 1))
            self.assertEqual(result["reasons"], {"snapshot_changed": 1})
            self.assertEqual(request_body(server.requests[0][3])["evidence"][0]["text"], hidden)

        self.assertEqual(w.query("SELECT body,origin FROM facts"), [(local, "rule_only")])
        self.assertEqual(w.query("SELECT state,used_in,used_out,error_code FROM usage_ledger"),
                         [("settled", 53, 11, "snapshot_changed")])

    def test_b0_02_original_names_hide_existing_briefs_without_rescan(self):
        """
        在不重扫的情况下按双空格和超长原名撤回本地展示与模型发送资格。

        @return 无。
        """
        w = self.ws
        self.memory()
        source = self.source()
        names = ("Atlas  Build", "长" * 89 + "ab")
        ids = ("double-title", "long-title")
        self.assertEqual(len(names[1].encode()), 269)
        for external_id, name in zip(ids, names):
            root = w.project / external_id
            root.mkdir()
            source.add_project(external_id, root, name)
            source.thread(external_id + "-thread", at=now_ms() - 1_500_000, project=external_id)
        w.call("scan")
        rows = w.query("SELECT project_key,name FROM projects WHERE external_id IN (?,?) ORDER BY external_id", ids)
        self.assertEqual([name for _, name in rows], ["Atlas Build", "长" * 85])
        for key, _ in rows:
            w.call("add", "尚可见的原名项目规则", "--kind", "rule", "--project", key)
        w.call("compact", "--force")
        before = w.call("brief")[0]
        self.assertEqual((before["state"], before["active_projects"]), ("ready", 2))
        self.assertEqual(len(before["brief"]["workstreams"]), 2)
        for key, _ in rows:
            self.assertEqual(w.call("brief", "--project", key)[0]["state"], "ready")

        with HTTPStub() as server:
            w.configure(source={"ignore_projects": ["name:" + names[0], names[1]]},
                        distill={"provider": "openai_compatible", "openai_compatible": {
                            "base_url": server.base, "model": "fixture-model"}})
            for key, _ in rows:
                hidden = w.call("brief", "--project", key, expected=6)[0]
                self.assertEqual(hidden["error"]["code"], "E_NOT_FOUND")
            overall = w.call("brief")[0]
            self.assertEqual((overall["state"], overall["brief"], overall["projects"]), ("empty", None, []))
            self.assertEqual(w.call("compact", "--force")[0]["provider_calls"], 0)
            self.assertEqual(server.requests, [])

    def test_b0_03_add_cwd_never_falls_back_from_hidden_nested_root(self):
        """
        隐藏子项目的字面路径和同卷大小写别名均不能向父项目写入事实。

        @return 无。
        """
        w = self.ws
        _, con = self.memory()
        nested = w.project / "Private-Scope"
        leaf = nested / "src"
        leaf.mkdir(parents=True)
        parent = register_project(con, ProjectRef("manual", "visible-parent", "可见父工程", w.project))
        child = register_project(con, ProjectRef("manual", "private-child", "隐藏子工程", nested))
        alias = w.project / "PRIVATE-SCOPE" / leaf.name
        targets = (leaf, alias) if alias.exists() and alias.samefile(leaf) else (leaf,)
        marker = "不能越过项目边界的记录"

        for ignored, enabled in ((["id:private-child"], True), ([f"path:{nested}"], True), ([], False)):
            w.configure(source={"ignore_projects": ignored})
            con.execute("UPDATE projects SET enabled=? WHERE id=?", (enabled, child))
            for directory in targets:
                with self.subTest(ignored=ignored, enabled=enabled, directory=directory.name, alias=directory == alias):
                    result, _ = w.call("add", marker, "--kind", "rule", "--cwd", str(directory), expected=6)
                    self.assertEqual(result["error"]["code"], "E_NOT_FOUND")
        self.assertEqual(w.query("SELECT count(*) FROM facts WHERE project_id=?", (parent,)), [(0,)])
        self.assertEqual(w.query("SELECT count(*) FROM facts"), [(0,)])

        w.call("add", "可核验的全局规则", "--kind", "rule", "--global")
        with HTTPStub() as server:
            server.respond = valid_response
            self.external(server)
            result = w.call("compact", "--force")[0]
            self.assertEqual((result["provider_calls"], len(server.requests)), (1, 1))
            sent = request_body(server.requests[0][3])
            self.assertEqual((sent["scope"], sent["projects"]), ("global", []))
            self.assertNotIn(marker, json.dumps(sent, ensure_ascii=False))

    def test_b0_04_cjk_adjacent_private_ids_never_reach_http_or_qoder(self):
        """
        用两个真实适配器捕获项目与全局包，检查人工正文也不能传输已登记身份。

        @return 无。
        """
        w = self.ws
        self.memory()
        source = self.source()
        external_id, thread = "src-identity", "source-private-thread"
        source.add_project(external_id, w.project, "Private Project Name")
        run = source.thread(thread, at=now_ms() - 1_500_000, project=external_id)
        message = "custom-private-message"
        source.message(message, thread, run, now_ms() - 1_500_010, "合成源输入。")
        w.call("scan")
        key = w.query("SELECT project_key FROM projects WHERE external_id=?", (external_id,))[0][0]
        marker = "合格的发布规则"
        project_args = ("--project", key)
        public_id = w.call("add", marker, "--kind", "rule", *project_args)[0]["public_id"]
        forbidden = (external_id, "Private Project Name", thread, run, message, public_id)
        for value in forbidden:
            w.call("add", f"发布前请检查{value}项目。", "--kind", "rule", *project_args)

        with HTTPStub() as server:
            server.respond = valid_response
            self.external(server)
            self.assertEqual(w.call("compact", "--force", *project_args)[0]["provider_calls"], 2)
            packets = [request_body(entry[3]) for entry in server.requests]

        binary, report = w.root / "fake-qoder", w.root / "captured-qoder.json"
        binary.write_bytes(f"#!{sys.executable} -B\n".encode() + (FIXTURES / "fake_qoder.py").read_bytes())
        binary.chmod(0o700)
        settings = {"provider": "qoder_cli", "qoder_cli": {"executable": str(binary), "model": "fixture-model"}}
        env = {"EMEM_FIXTURE_MODE": "success", "EMEM_FIXTURE_REPORT": str(report)}
        w.configure(distill=settings, source={"ignore_projects": ["id:global"]})
        self.assertEqual(w.call("compact", "--force", *project_args, env=env)[0]["provider_calls"], 1)
        packets.append(json.loads(report.read_bytes())["stdin"])
        w.configure(distill=settings)
        self.assertEqual(w.call("compact", "--global", "--force", env=env)[0]["provider_calls"], 1)
        packets.append(json.loads(report.read_bytes())["stdin"])

        self.assertEqual([p["scope"] for p in packets], ["project", "global", "project", "global"])
        for packet in packets:
            text = json.dumps(packet, ensure_ascii=False)
            self.assertIn(marker, text)
            for value in forbidden:
                self.assertNotIn(value, text)

    def test_b0_05_expired_input_cannot_clear_new_formal_briefs(self):
        """
        真实整理先实体化到期事实，后续重复实体化也不清除无依赖的双层正式正文。

        @return 无。
        """
        w = self.ws
        cfg, con = self.memory()
        project = self.project(con, "expiry-case")
        key = project["project_key"]
        at = now_ms() - 2000
        expired, = self.add(con, cfg, project, "先前到期的检查记录", at=at, expiry=at + 1000)
        self.add(con, cfg, project, *(f"当前规则第 {i} 项" for i in range(10)), at=at)
        overall = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        self.add(con, cfg, overall, "我长期使用合成系统 fixtureSystem。", at=at, kind=Kind.PREFERENCE)
        status_sql = "SELECT status FROM facts WHERE public_id=?"
        self.assertEqual(w.query(status_sql, (expired,)), [("active",)])
        seen = []

        with HTTPStub() as server:
            def respond(payload):
                """
                从独立连接记录模型请求到达时的实体状态。

                @param payload 实际发出的合成请求。
                @return 与请求作用域相符的正式简报响应。
                """
                seen.extend(w.query(status_sql, (expired,)))
                return valid_response(payload)

            server.respond = respond
            self.external(server)
            result = w.call("compact")[0]
            self.assertEqual((result["provider_calls"], result["refreshed"], result["retired"]), (2, 2, 0))
            self.assertEqual(seen, [("expired",)] * 2)
            self.assertEqual([request_body(entry[3])["scope"] for entry in server.requests], ["project", "global"])
            for _, _, _, payload in server.requests:
                self.assertNotIn("先前到期的检查记录", payload["messages"][1]["content"])

            briefs = "SELECT brief_json,generated_at,last_compacted_at,mode FROM briefs ORDER BY project_id"
            saved = w.query(briefs)
            self.assertEqual([row[3] for row in saved], ["external", "external"])
            self.assertEqual(w.query("SELECT count(*) FROM brief_baseline WHERE project_id=?", (project["id"],)), [(10,)])
            # 模拟旧行尚未实体化，由后续独立 render 再次处理。
            con.execute("UPDATE facts SET status='active',retired_at=NULL WHERE public_id=?", (expired,))
            w.call("render")
            self.assertEqual(w.query(status_sql, (expired,)), [("expired",)])
            quiet = w.call("compact")[0]
            self.assertEqual((quiet["provider_calls"], quiet["refreshed"], len(server.requests)), (0, 0, 2))
            self.assertEqual(w.query(briefs), saved)

        for args in (("--project", key), ("--global",)):
            brief = w.call("brief", *args)[0]
            self.assertEqual((brief["state"], brief["mode"]), ("ready", "external"))
        views = w.home / "views"
        self.assertIn(PROJECT_BODY["position"], (views / "projects" / key / "BRIEF.md").read_text(encoding="utf-8"))
        self.assertIn("我长期使用合成系统 fixtureSystem。", (views / "global" / "BRIEF.md").read_text(encoding="utf-8"))

    def test_hard_sensitive_brief_cannot_retire_but_safe_markdown_can(self):
        """
        有合法淘汰时，凭证整份拒收；安全 Markdown 与无逐字证据的文件名可规范化写入。

        @return 无。
        """
        w = self.ws
        cfg, con = self.memory()
        texts = ("发布必须核对 config.toml。", *(f"发布必须核对独立字段 {i}。" for i in range(4)))
        project = self.record_source(con, cfg, self.source(), texts)
        key = project["project_key"]
        ordered = w.query("SELECT id,body FROM facts ORDER BY occurred_at,recorded_at,id")
        old, new = ordered[0], ordered[-1]
        secret = "fixtureonly" + "0011223344556677"
        bad = (f"```text\n正文\napi_key={secret}\n```", ("待核验" * 3000) + f"\nBearer {secret}")
        safe = "## 核验\n```text\n- 查看 [本地配置](fresh.toml)\n```\n---\n2. 检查 config.toml:12。"
        good = "核验\n查看 本地配置 (fresh.toml)\n检查 config.toml:12。"
        responses = iter((*bad, safe))

        def respond(payload):
            """
            每次项目请求返回相同的合法替代关系，仅切换候选栏目正文。

            @param payload 本次实际收到的整理请求。
            @return 包含合法关系和指定正文的合成响应。
            """
            packet = request_body(payload)
            if packet["scope"] == "global":
                return completion(candidate(packet))
            aliases = {f["text"]: f["id"] for f in packet["facts"]}
            result = candidate(packet, [{"old_id": aliases[old[1]], "replaced_by": aliases[new[1]]}])
            result["brief"] = {**PROJECT_BODY, "position": next(responses)}
            return completion(result)

        with HTTPStub() as server:
            server.respond = respond
            self.external(server)
            for text in bad:
                with self.subTest(text=text):
                    report = w.call("compact", "--project", key, "--force")[0]
                    self.assertEqual((report["retired"], report["reasons"], report["filtered_reasons"]),
                                     (0, {"E_CANDIDATE_INVALID": 1}, {"sensitive_output": 1}))
                    self.assertEqual(w.query("SELECT old_id FROM fact_retirements"), [])
                    self.assertEqual(w.query("SELECT count(*) FROM facts WHERE status='active'"), [(5,)])
                    brief = w.call("brief", "--project", key)[0]
                    self.assertEqual((brief["mode"], brief["provider"], brief["fallback_reason"]),
                                     ("fallback", "rule_only", "E_CANDIDATE_INVALID"))
                    self.assertNotIn(text, (w.home / "views/projects" / key / "BRIEF.md").read_text(encoding="utf-8"))
            passed = w.call("compact", "--project", key, "--force")[0]
            self.assertEqual((passed["retired"], passed["fallback"], passed["filtered_reasons"]), (1, 0, {}))

        self.assertEqual(w.query("SELECT old_id,replaced_by FROM fact_retirements"), [(old[0], new[0])])
        self.assertEqual(w.query("SELECT error_code FROM usage_ledger WHERE compact_project_id=? ORDER BY id", (project["id"],)),
                         [("E_CANDIDATE_INVALID:sensitive_output",), ("E_CANDIDATE_INVALID:sensitive_output",), (None,)])
        brief = w.call("brief", "--project", key)[0]
        self.assertEqual((brief["mode"], brief["brief"]["position"]), ("external", good))

    def test_b0_07_sync_recovers_stage_two_crash_before_stage_one_circuit_check(self):
        """
        两次失败和一次真实子进程中断后，下一次 sync 在 Stage 1 外发前恢复共同熔断。

        @return 无。
        """
        w = self.ws
        self.memory()
        self.source().thread("queued-after-crash", at=now_ms() - 1_500_000, text="发布必须核对待蒸馏记录。")
        w.call("scan")
        self.assertEqual(w.call("scan")[0]["queued"], 1)
        ledger = "SELECT job_id,compact_project_id,state,error_code FROM usage_ledger ORDER BY id"
        failed = (None, 1, "unknown", "E_PROVIDER_HTTP")

        with HTTPStub() as server:
            self.external(server)
            server.status = 503
            for i in range(2):
                w.call("add", f"全局既定规范第 {i} 项", "--kind", "rule", "--global")
                compacted = w.call("compact", "--global", "--force")[0]
                self.assertEqual((compacted["provider_calls"], compacted["reasons"]), (1, {"E_PROVIDER_HTTP": 1}))
            self.assertEqual(w.query(ledger), [failed, failed])
            w.call("add", "第三项全局规范", "--kind", "rule", "--global")
            server.status = 200
            server.received.clear()
            server.hold = True
            argv = [sys.executable, "-B", "-m", "easy_memory", "--home", str(w.home), "--json", "compact", "--global", "--force"]
            reserved = (None, 1, "reserved", None)
            with subprocess.Popen(argv, cwd=w.root, env=w.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                try:
                    self.assertTrue(server.received.wait(5))
                    self.assertEqual(w.query(ledger), [failed, failed, reserved])
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    proc.communicate(timeout=5)
                    server.hold = False
                    server.release.set()

            before = w.snapshot()
            for args in (("distill", "--dry-run"), ("compact", "--global", "--force", "--dry-run"), ("budget",)):
                w.call(*args)
            self.assertEqual(w.snapshot(), before)
            self.assertEqual(w.query(ledger), [failed, failed, reserved])

            sync = w.call("sync")[0]
            stage_one = sync["distill"]
            self.assertEqual((stage_one["selected"], stage_one["provider_calls"], stage_one["reasons"]), (1, 0, {"circuit_open": 1}))
            self.assertTrue(sync["degraded"])
            self.assertEqual(w.query(ledger), [failed, failed, (None, 1, "unknown", "E_PROVIDER_INTERRUPTED")])
            self.assertEqual(len(server.requests), 3)
            circuit = w.call("budget")[0]["circuit"]
            self.assertEqual((circuit["open"], circuit["failures"]), (True, 3))

    def test_b0_08_global_reuses_complete_formal_sections_or_projects_safe_facts(self):
        """
        验证 768B 事实投影不丢弃、正式四栏按原样复用，超限或旧正文不合格时才改用缩略或投影。

        @return 无。
        """
        w = self.ws
        cfg, con = self.memory()
        project = self.project(con, "reuse")
        key = project["project_key"]
        projected_sentence = "存" * 238 + "。"
        text = projected_sentence + "档" * 17
        self.assertEqual(len(text.encode()), 768)
        self.add(con, cfg, project, text)
        formal_sentence = "整" * 199 + "。"
        formal = {**PROJECT_BODY, "position": formal_sentence + "续" * 58, "open_items": "等待独立验收"}

        def respond(payload):
            """
            返回与本地投影有明确区别的正式四栏。

            @param payload 本次实际发出的合成请求。
            @return 模拟项目正式整理或全局结果。
            """
            packet = request_body(payload)
            result = candidate(packet)
            if packet["scope"] == "project":
                result["brief"] = formal
            return completion(result)

        with HTTPStub() as server:
            server.respond = respond
            self.external(server)
            self.assertEqual(w.call("compact", "--global", "--force")[0]["provider_calls"], 1)
            first = request_body(server.requests[-1][3])["projects"][0]
            self.assertEqual((first["project"], first["brief"]["architecture"]), (key, projected_sentence))

            self.assertEqual(w.call("compact", "--project", key, "--force")[0]["provider_calls"], 1)
            self.assertEqual(w.call("brief", "--project", key)[0]["brief"], formal)
            self.assertEqual(w.call("compact", "--global", "--force")[0]["provider_calls"], 1)
            last = server.requests[-1]
            full = request_body(last[3])["projects"]
            self.assertEqual([(p["project"], p["brief"]) for p in full], [(key, formal)])

            cap = int(last[2]["Content-Length"]) - 100
            self.external(server, max_input_tokens=cap)
            fitted = w.call("compact", "--global", "--force")[0]
            self.assertEqual((fitted["provider_calls"], fitted["items"][0]["limited"]), (1, True))
            self.assertLessEqual(int(server.requests[-1][2]["Content-Length"]), cap)
            shortened, = request_body(server.requests[-1][3])["projects"]
            self.assertEqual(shortened["project"], key)
            self.assertEqual(shortened["brief"]["open_items"], formal["open_items"])
            self.assertEqual(shortened["brief"]["position"], formal_sentence)

            self.external(server)
            harmless = {**formal, "open_items": "核对 `new_reference.toml`。"}
            con.execute("UPDATE briefs SET brief_json=? WHERE project_id=?", (json.dumps(harmless), project["id"]))
            self.assertEqual(w.call("compact", "--global", "--force")[0]["provider_calls"], 1)
            self.assertEqual(request_body(server.requests[-1][3])["projects"][0]["brief"], harmless)
            for unsafe in ("发布前检查src-reuse项目。", "读取 /local/fixture.txt。", "[已脱敏] 应仅保留本地"):
                with self.subTest(unsafe=unsafe):
                    # 模拟仍有当前指纹的旧版存量正文，复用时不得跳过核验。
                    raw = json.dumps({**formal, "open_items": unsafe}, ensure_ascii=False)
                    con.execute("UPDATE briefs SET brief_json=? WHERE project_id=?", (raw, project["id"]))
                    self.assertEqual(w.call("compact", "--global", "--force")[0]["provider_calls"], 1)
                    projected, = request_body(server.requests[-1][3])["projects"]
                    self.assertEqual(projected, first)
                    self.assertNotIn(unsafe, json.dumps(projected, ensure_ascii=False))

    def test_percent_encoded_roots_stay_local_in_facts_and_formal_briefs(self):
        """
        用真实 HTTP 检验四类 URL 边界前缀，以及带编码字段分隔符的等价路径；公开 URL 和回包照常保留。

        @return 无。
        """
        w = self.ws
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="emem-encoded-", dir="/tmp"))).resolve()
        source_settings = {"local_roots": [str(w.root), str(parent)]}
        cfg, con = self.memory(source=source_settings)
        source = self.source()
        fixtures = {"encoded-space": "Private Team", "encoded-cjk": "合成私有目录"}
        for i, (key, folder) in enumerate(fixtures.items()):
            root = parent / folder
            root.mkdir()
            source.add_project(key, root, f"隔离登记工程 {i}")
        scan(con, cfg, TICK - 3)
        hidden = dict(w.query("SELECT external_id,root FROM projects WHERE external_id IN (?,?)", tuple(fixtures)))
        host = "https://example.invalid"
        private_urls = [host + quote(hidden["encoded-space"]) + "/guide",
                        host + "/" + quote(hidden["encoded-cjk"], safe="") + "/guide"]
        prefixes = ("?tab=示例&path=", "?tag=O'Reilly&path=", "?tab=示例#", ";tag=示例;dir=")
        for root in hidden.values():
            prefix, name = root.rsplit("/", 1)
            dotted = f"{prefix}/.//{name}/../public"
            via_parent = quote(f"{prefix}/staging/../{name}", safe="")
            private_urls.extend((host + quote(root) + "/../public",
                                 host + quote(root) + "/%2E%2E/public",
                                 host + quote(dotted),
                                 f"{host}/docs?path={quote(root)}/../public&tab=api",
                                 f"{host}/docs?tab=api;path={quote(dotted, safe='')}#section-1",
                                 f"{host}/docs?path={quote_plus(dotted, safe='/')}",
                                 f"{host}/docs?path={via_parent}&next=/../public",
                                 f"{host}/docs#{quote(dotted)}",
                                 f"{host}/docs#view=api&dir={quote(dotted, safe='')}",
                                 f"{host}/docs;v=1;dir={quote(dotted, safe='')}",
                                 f"{host}/docs;dir={quote(root)}/guide"))
            for spelling in (root + "/guide", dotted, f"{prefix}/staging/../{name}"):
                private_urls.extend(host + "/docs" + start + encode(spelling, safe="")
                                    for start in prefixes for encode in (quote, quote_plus))
        prefix, name = hidden["encoded-space"].rsplit("/", 1)
        for separator in "&;#=?":
            spelling = f"{prefix}/R{separator}D/../{name}"
            private_urls.extend(host + "/docs" + start + encode(spelling, safe="")
                                for start in prefixes for encode in (quote, quote_plus))
        private_urls = list(dict.fromkeys(private_urls))
        public = [host + "/docs/public%20guide/%E5%BC%95%E7%94%A8;v=1?tab=api#section-1",
                  *(host + "/docs" + start + "%2Fpublic%2Fguide" for start in prefixes),
                  host + "/docs" + prefixes[0] + quote("/public/R&D/../guide", safe="")]
        (pid,), = w.query("SELECT id FROM projects WHERE external_id='fixture-project'")
        visible = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        reuse = self.project(con, "encoded-brief")
        blocked = tuple(f"个人核对文档 {i}：{url}。" for i, url in enumerate(private_urls))
        allowed = tuple(f"个人核对公开文档 {i}：{url}。" for i, url in enumerate(public)) + (
            "个人习惯：发布前核对 `docs/guide.md`。", "个人习惯：每次检查公开说明。")
        self.add(con, cfg, visible, *blocked, *allowed, kind=Kind.PREFERENCE)
        safe_rule = "发布前必须核对合成项目档案。"
        self.add(con, cfg, reuse, safe_rule)
        formal = PROJECT_BODY.copy()

        def respond(payload):
            """
            使合成正式简报来自真实整理响应，而不是直接注入存储。

            @param payload 实际发给本机 HTTP 伪服务的请求。
            @return 当前作用域的合约响应。
            """
            packet = request_body(payload)
            result = candidate(packet)
            if packet["project"] == reuse["project_key"]:
                result["brief"] = formal
            return completion(result)

        with HTTPStub() as server:
            server.respond = respond
            cfg = w.configure(source={**source_settings, "ignore_projects": [f"id:{key}" for key in fixtures]},
                              distill={"provider": "openai_compatible",
                                       "openai_compatible": {"base_url": server.base, "model": "fixture-model"}},
                              budget={"daily_calls": 0})
            first = self.run_compact(con, cfg, force=True)
            self.assertEqual((first["provider_calls"], first["fallback"]), (3, 0))
            packets = [request_body(entry[3]) for entry in server.requests]
            direct = next(p for p in packets if p["project"] == visible["project_key"])
            global_packet = packets[-1]
            self.assertEqual(global_packet["scope"], "global")
            for packet in (direct, global_packet):
                with self.subTest(scope=packet["scope"]):
                    self.assertCountEqual([fact["text"] for fact in packet["facts"]], allowed)
                    raw = json.dumps(packet, ensure_ascii=False)
                    for url in private_urls:
                        self.assertNotIn(url, raw)

            for i, url in enumerate((*private_urls, *public), 1):
                with self.subTest(brief_url=url):
                    formal["position"] = f"已核对 [示例指南]({url})。"
                    report = self.run_compact(con, cfg, at=TICK + i, selected=reuse["id"], force=True)
                    self.assertEqual((report["provider_calls"], report["fallback"]), (1, 0))
                    ((stored,),) = w.query("SELECT brief_json FROM briefs WHERE project_id=?", (reuse["id"],))
                    position = f"已核对 示例指南 ({url})。"
                    self.assertEqual(json.loads(stored)["position"], position)
                    self.assertEqual(self.run_compact(con, cfg, TICK + i, selected=1, force=True)["provider_calls"], 1)
                    last = request_body(server.requests[-1][3])
                    reused = next(p["brief"] for p in last["projects"] if p["project"] == reuse["project_key"])
                    if url in public:
                        self.assertEqual(reused["position"], position)
                    else:
                        self.assertNotIn(url, json.dumps(last, ensure_ascii=False))
                        self.assertEqual(reused["architecture"], safe_rule)

    def test_b1_01_hidden_project_source_ids_are_excluded_from_all_outgoing_text(self):
        """
        采集后隐藏来源工程；用实际 HTTP 和 Qoder 检查事实、复用正文及缩略投影。

        @return 无。
        """
        w = self.ws
        cfg, con = self.memory()
        source = self.source()
        hidden = "hidden-source"
        root = w.project / hidden
        root.mkdir()
        source.add_project(hidden, root, "从外发范围撤回的工程")
        thread, run, message, literal = "private-thread-x73", "stored.batch:opaque-run", "retained-message-x81", "隐藏来源消息六"
        at = now_ms() - 1_500_000
        original_run = source.thread(thread, at=at, project=hidden)
        source.con.execute("UPDATE orchestration_v2_projection_runs SET run_id=? WHERE run_id=?", (run, original_run))
        source.con.execute("UPDATE orchestration_v2_projection_messages SET run_id=? WHERE run_id=?", (run, original_run))
        source.message(message, thread, run, at - 2, "影子项目的合成输入。")
        source.message(literal, thread, run, at - 2, "字面消息身份的合成输入。")
        w.call("scan")
        self.assertEqual(w.query("SELECT thread_id FROM sessions"), [(thread,)])
        self.assertEqual(w.query("SELECT DISTINCT run_id FROM source_events"), [(run,)])
        self.assertCountEqual(w.query("SELECT message_id FROM source_events WHERE message_id IN (?,?)", (message, literal)),
                              [(message,), (literal,)])

        visible = con.execute("SELECT * FROM projects WHERE external_id='fixture-project'").fetchone()
        overall = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        cached, clipped = (self.project(con, label) for label in ("cached-summary", "clipped-summary"))
        project_rule, global_rule = "项目发布前必须复核回执。", "全局应保留报告结论。"
        unsafe = (f"核对{thread}本次记录。", f"核对上下文:{run}:完成状态。", f"核对{message}原文。", f"核对前缀A{literal}B正文。")
        self.add(con, cfg, visible, project_rule, *unsafe)
        self.add(con, cfg, overall, global_rule, *unsafe)
        cached_rule, clipped_note = "缓存正文仍有独立规则。", "缩略工程仍有安全定位。"
        self.add(con, cfg, cached, cached_rule)
        self.run_compact(con, cfg, now_ms(), selected=cached["id"], force=True)
        cached_body = {**PROJECT_BODY, "open_items": f"存量正式正文提及{message}旧记录。"}
        con.execute("UPDATE briefs SET brief_json=? WHERE project_id=?", (json.dumps(cached_body), cached["id"]))

        wide, rest = divmod(717 - len(thread), 3)
        prefix = "查" * wide + "x" * rest + " " + thread
        self.assertEqual(len(prefix.encode()), 718)
        self.add(con, cfg, clipped, prefix + "-extra")
        self.add(con, cfg, clipped, clipped_note, at=at, kind=Kind.NOTE)
        project_args = ("--project", visible["project_key"])
        ignored = ["id:" + hidden]

        with HTTPStub() as server:
            server.respond = valid_response
            w.configure(source={"ignore_projects": ignored}, distill={"provider": "openai_compatible",
                        "openai_compatible": {"base_url": server.base, "model": "fixture-model"}})
            report = w.call("compact", "--force", *project_args)[0]
            self.assertEqual((report["provider_calls"], report["fallback"]), (1, 0))
            report = w.call("compact", "--global", "--force")[0]
            self.assertEqual((report["provider_calls"], report["fallback"], len(server.requests)), (1, 0, 2))
            packets = [request_body(entry[3]) for entry in server.requests]

        binary, capture = w.root / "fake-qoder", w.root / "captured-qoder.json"
        binary.write_bytes(f"#!{sys.executable} -B\n".encode() + (FIXTURES / "fake_qoder.py").read_bytes())
        binary.chmod(0o700)
        provider = {"provider": "qoder_cli", "qoder_cli": {"executable": str(binary), "model": "fixture-model"}}
        env = {"EMEM_FIXTURE_MODE": "success", "EMEM_FIXTURE_REPORT": str(capture)}
        w.configure(distill=provider, source={"ignore_projects": [*ignored, "id:global"]})
        self.assertEqual(w.call("compact", "--force", *project_args, env=env)[0]["provider_calls"], 1)
        packets.append(json.loads(capture.read_bytes())["stdin"])
        w.configure(distill=provider, source={"ignore_projects": ignored})
        self.assertEqual(w.call("compact", "--global", "--force", env=env)[0]["provider_calls"], 1)
        packets.append(json.loads(capture.read_bytes())["stdin"])

        self.assertEqual([p["scope"] for p in packets], ["project", "global", "project", "global"])
        for packet in packets:
            text = json.dumps(packet, ensure_ascii=False)
            for value in (thread, run, message, literal):
                self.assertNotIn(value, text)
            expected = project_rule if packet["scope"] == "project" else global_rule
            self.assertEqual([fact["text"] for fact in packet["facts"]], [expected])
            if packet["scope"] == "global":
                briefs = {p["project"]: p["brief"] for p in packet["projects"]}
                self.assertEqual(briefs[cached["project_key"]]["architecture"], cached_rule)
                self.assertEqual(briefs[clipped["project_key"]]["position"], clipped_note)
                self.assertEqual(briefs[clipped["project_key"]]["architecture"], prefix.rsplit(" ", 1)[0] + "…")

    def test_b1_02_truncated_names_are_blocked_without_matching_short_name_prefixes(self):
        """
        通过实际全局预整理与全量强制整理拦截原始长名，保持普通短名的双边界。

        @return 无。
        """
        w = self.ws
        cfg, con = self.memory()
        source = self.source()
        names = {"ascii-long": "Z" * 256 + "OriginalTitle", "cjk-long": "长" * 89 + "末尾",
                 "mixed-long": "R" * 253 + "\U00020000Tail", "short-title": "Atlas"}
        self.assertEqual(len(names["ascii-long"].encode()), 269)
        for key, name in names.items():
            root = w.project / key
            root.mkdir()
            source.add_project(key, root, name)
        w.call("scan")
        registered = dict(w.query("SELECT external_id,name FROM projects"))
        self.assertEqual({key: registered[key] for key in names},
                         {"ascii-long": "Z" * 256, "cjk-long": "长" * 85, "mixed-long": "R" * 253, "short-title": "Atlas"})

        con.execute("UPDATE projects SET enabled=0 WHERE external_id IN ('ascii-long','cjk-long','mixed-long','short-title')")
        visible = con.execute("SELECT * FROM projects WHERE external_id='fixture-project'").fetchone()
        overall = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        allowed = "可识别的普通业务标识 AtlasEnterprise 不等于单独的项目名。"
        unsafe = [f"禁止带出项目名{name}的定位文本。" for name in names.values()]
        for row in (visible, overall):
            self.add(con, cfg, row, allowed, *unsafe)

        with HTTPStub() as server:
            server.respond = valid_response
            self.external(server)
            self.assertEqual(w.call("compact", "--global", "--force")[0]["provider_calls"], 1)
            self.assertEqual(w.call("compact", "--force")[0]["provider_calls"], 2)
            packets = [request_body(entry[3]) for entry in server.requests]

        self.assertEqual([p["scope"] for p in packets], ["global", "project", "global"])
        for packet in packets:
            self.assertEqual([fact["text"] for fact in packet["facts"]], [allowed])
            raw = json.dumps(packet, ensure_ascii=False)
            for key in ("ascii-long", "cjk-long", "mixed-long"):
                self.assertNotIn(names[key], raw)
                self.assertNotIn(registered[key], raw)
            self.assertNotIn(unsafe[-1], raw)
            if packet["scope"] == "global":
                brief, = [p["brief"] for p in packet["projects"]]
                self.assertEqual(brief["architecture"], allowed)

    def test_mixed_retirements_store_legal_relations_and_brief_without_degrading(self):
        """
        八条实发自动事实中，包外、重复和超额关系不妨碍两个合法替代同事务落库。

        @return 无。
        """
        w = self.ws
        cfg, con = self.memory()
        texts = ("发布必须核对 config.toml。", *(f"发布必须核对独立回归记录 {i}。" for i in range(7)))
        project = self.record_source(con, cfg, self.source(), texts)
        key = project["project_key"]
        ordered = w.query("SELECT id,body,origin FROM facts ORDER BY occurred_at,recorded_at,id")
        self.assertEqual([row[2] for row in ordered], ["rule_only"] * 8)
        good = "已核对 `fresh.csv:12` 与 `review.xyz:5`；参考 https://example.invalid/a.vue。"

        def respond(payload):
            """
            用实发别名生成两个同目标关系，并混入无效项。

            @param payload 本机伪供应商收到的请求。
            @return 合法正文及混合关系。
            """
            packet = request_body(payload)
            if packet["scope"] == "global":
                return completion(candidate(packet, [{"old_id": "a9", "replaced_by": "a1"}]))
            self.assertEqual(packet["max_retirements"], 2)
            self.assertCountEqual([fact["text"] for fact in packet["facts"]], texts)
            aliases = {row["text"]: row["id"] for row in packet["facts"]}
            a, b, c, *_, target = [aliases[row[1]] for row in ordered]
            pairs = [("a99", target), (a, target), (a, b), (b, target), (c, target)]
            rows = [{"old_id": x, "replaced_by": y} for x, y in pairs]
            result = candidate(packet, rows)
            result["brief"] = {**PROJECT_BODY, "position": good}
            return completion(result)

        with HTTPStub() as server:
            server.respond = respond
            self.external(server)
            report = w.call("compact", "--project", key, "--force")[0]
        self.assertEqual((report["provider_calls"], report["retired"], report["fallback"], report["degraded"]), (2, 2, 0, False))
        self.assertEqual((report["reasons"], report["filtered_reasons"]), ({}, {"invalid_retirement": 4}))
        self.assertEqual(w.query("SELECT old_id,replaced_by FROM fact_retirements ORDER BY old_id"),
                         sorted((row[0], ordered[-1][0]) for row in ordered[:2]))
        self.assertEqual(w.query("SELECT error_code FROM usage_ledger ORDER BY id"),
                         [("FILTERED:invalid_retirement=3",), ("FILTERED:invalid_retirement=1",)])
        self.assertEqual(w.query("SELECT count(*) FROM facts WHERE status='active'"), [(6,)])
        brief = w.call("brief", "--project", key)[0]
        self.assertEqual((brief["mode"], brief["brief"]["position"]), ("external", good))

    def test_b2_01_absolute_paths_and_hidden_roots_stay_out_of_both_providers(self):
        """
        复核旧事实、正式简报与截断投影的真实请求，同时验证正常内容确实外发。

        @return 无。
        """
        w = self.ws
        cfg, con = self.memory()
        source = self.source()
        root = w.root / "private-folder-771"
        root.mkdir()
        source.add_project("hidden", root, "已排除的合成工程")
        source.thread("hidden-root-thread", project="hidden")
        w.call("scan")
        self.assertEqual(w.query("SELECT root FROM projects WHERE external_id='hidden'"), [(root.as_posix(),)])

        visible = con.execute("SELECT * FROM projects WHERE external_id='fixture-project'").fetchone()
        overall = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        cached, clipped = (self.project(con, label) for label in ("cache-root-projection", "clip-root-projection"))
        control = ("保留 src/core.py、实付/实收、研发/测试/上线、高/中/低 和 gpt-6.3-astra/high，"
                   "查看https://example.invalid/指南/opt/current。")
        unsafe = (f"部署目录{root}/infra。", "日志置于/opt/acme-b2/private-dir。", "目录 /opt/acme-b2/other。",
                  f"定位键为 scope{root}/infra。")
        for scope, prefix in ((visible, "项目："), (overall, "全局：")):
            self.add(con, cfg, scope, prefix + control)
            legacy = self.add(con, cfg, scope, *(f"存量事实 {i}。" for i in range(len(unsafe))))
            # 直接恢复旧正文，避免人工写入入口先把测试路径清洗掉。
            con.executemany("UPDATE facts SET body=? WHERE public_id=?", zip(unsafe, legacy))

        cached_rule, clipped_note = "缓存工程仍保留已核验的规则。", "缩略工程仍有安全定位。"
        self.add(con, cfg, cached, cached_rule)
        self.run_compact(con, cfg, now_ms(), selected=cached["id"], force=True)
        stale = {**PROJECT_BODY, "open_items": unsafe[0]}
        con.execute("UPDATE briefs SET brief_json=? WHERE project_id=?", (json.dumps(stale), cached["id"]))
        self.add(con, cfg, clipped, "核" * 238 + "/tmpSuffix")
        self.add(con, cfg, clipped, clipped_note, at=now_ms(), kind=Kind.NOTE)

        project_args = ("--project", visible["project_key"])
        ignored = ["id:hidden"]
        with HTTPStub() as server:
            server.respond = valid_response
            w.configure(source={"ignore_projects": ignored}, distill={"provider": "openai_compatible",
                        "openai_compatible": {"base_url": server.base, "model": "fixture-model"}})
            report = w.call("compact", "--force", *project_args)[0]
            self.assertEqual((report["provider_calls"], report["fallback"]), (1, 0))
            report = w.call("compact", "--global", "--force")[0]
            self.assertEqual((report["provider_calls"], report["fallback"], len(server.requests)), (1, 0, 2))
            packets = [request_body(entry[3]) for entry in server.requests]

        binary, capture = w.root / "fake-root-qoder", w.root / "captured-root-qoder.json"
        binary.write_bytes(f"#!{sys.executable} -B\n".encode() + (FIXTURES / "fake_qoder.py").read_bytes())
        binary.chmod(0o700)
        settings = {"provider": "qoder_cli", "qoder_cli": {"executable": str(binary), "model": "fixture-model"}}
        env = {"EMEM_FIXTURE_MODE": "success", "EMEM_FIXTURE_REPORT": str(capture)}
        for args, exclusions in ((project_args, [*ignored, "id:global"]), (("--global",), ignored)):
            w.configure(distill=settings, source={"ignore_projects": exclusions})
            report = w.call("compact", "--force", *args, env=env)[0]
            self.assertEqual((report["provider_calls"], report["fallback"]), (1, 0))
            packets.append(json.loads(capture.read_bytes())["stdin"])

        self.assertEqual([p["scope"] for p in packets], ["project", "global", "project", "global"])
        for packet in packets:
            raw = json.dumps(packet, ensure_ascii=False)
            for marker in (root.name, "/opt/acme-b2/private-dir", "/opt/acme-b2/other"):
                self.assertNotIn(marker, raw)
            is_project = packet["scope"] == "project"
            self.assertEqual([f["text"] for f in packet["facts"]], [("项目：" if is_project else "全局：") + control])
            if not is_project:
                briefs = {p["project"]: p["brief"] for p in packet["projects"]}
                self.assertEqual(briefs[visible["project_key"]]["architecture"], "项目：" + control)
                self.assertEqual(briefs[cached["project_key"]]["architecture"], cached_rule)
                self.assertEqual(briefs[clipped["project_key"]]["position"], clipped_note)
                self.assertEqual(briefs[clipped["project_key"]]["architecture"], "暂无可核实记录。")

    def test_b3_01_cli_paths_and_samefile_aliases_stay_out_of_both_providers(self):
        """
        普通标点和同卷目录别名不会带出本机路径，安全引用仍可正常出包。

        @return 无。
        """
        self._assert_compact_path_privacy(url_boundaries=False)

    def test_r2_b0_01_url_and_normalized_aliases_stay_out_of_both_providers(self):
        """
        两种适配器的四类出包位置均保留正常网址、拦截等价路径及网址后的本机路径。

        @return 无。
        """
        self._assert_compact_path_privacy(url_boundaries=True)

    def test_r2_b1_01_parenthesized_roots_and_double_slashes_stay_out_of_both_providers(self):
        """
        双前导斜杠与网址里的括号目录别名均不外发，保留缩略栏的完整句子。

        @return 无。
        """
        self._assert_compact_path_privacy(url_boundaries=True, bracket_root=True)

    def _assert_compact_path_privacy(self, *, url_boundaries, bracket_root=False):
        """
        以真实 CLI 补录和整理覆盖直接事实、正式简报复用与截断投影。

        @param url_boundaries 是否在相同四类出包位置使用网址前驱和等价路径拼写。
        @param bracket_root 是否使用括号目录和双前导斜杠样例。
        @return 无。
        """
        w = self.ws
        _, con = self.memory()
        source = self.source()
        parent = (Path(self.enterContext(tempfile.TemporaryDirectory(prefix="emem-b3-", dir="/tmp")))
                  if sys.platform == "darwin" else w.tmp)
        alias = parent / ("excluded-tree-(701)" if bracket_root else "excluded-tree-701")
        alias.mkdir()
        root = alias.resolve(strict=True)
        self.assertTrue(root.samefile(alias))
        if sys.platform == "darwin":
            self.assertEqual(root, Path("/private") / alias.relative_to("/"))
            self.assertNotEqual(root, alias)

        spellings = dict.fromkeys((root, alias))
        upper = alias.with_name(alias.name.upper())
        if upper.exists():
            self.assertTrue(root.samefile(upper))
            spellings[upper] = None

        source.add_project("source-701", alias, "隔离项目七零一")
        settings = {"local_roots": [str(w.root), str(parent)]}
        w.configure(source=settings)
        w.call("scan")
        (hidden, registered, name), = w.query("SELECT project_key,root,name FROM projects WHERE external_id='source-701'")
        self.assertEqual((registered, name), (str(root), "隔离项目七零一"))
        w.call("add", "隔离工程的对外禁止记录。", "--kind", "rule", "--project", hidden)
        ignored = [f"path:{registered}"]
        settings["ignore_projects"] = ignored
        w.configure(source=settings)
        self.assertEqual(w.call("brief", "--project", hidden, expected=6)[0]["error"]["code"], "E_NOT_FOUND")

        (visible,), = w.query("SELECT project_key FROM projects WHERE external_id='fixture-project'")
        cached, clipped = (self.project(con, label)["project_key"] for label in ("cache-b3-701", "clip-b3-701"))
        host = "example.com"
        url = f"https://{host}/a/b"
        control = f"请保留 src/core.py、{url}、https://{host}:8443/a/b、实付/实收、研发/测试/上线。"
        variants = (f"{alias.parent}/./{alias.name}", f"{alias.parent}//{alias.name}") if url_boundaries else ()
        for spelling in variants:
            self.assertTrue(root.samefile(spelling))
        if bracket_root:
            private = "//opt/acme-r2/secondary"
            self.assertTrue(root.samefile("/" + variants[0]))
            cases = [(f"部署目录=/{variants[0]}。", "部署目录=[本地路径]。"),
                     (f"日志目录={private}。", "日志目录=[本地路径]。")]
        elif url_boundaries:
            private = "/opt/acme-r2/private-dir"
            cases = [(f"{prefix}日志置于:{private}。", f"{prefix}日志置于:[本地路径]。")
                     for prefix in (f"参考({url})", f"参考{url}", f"参考[{url}]")]
            cases += [(f"参考({url})部署目录:{path}/infra。", f"参考({url})部署目录:[本地路径]。") for path in variants]
        else:
            private = "/opt/acme-b3/private-dir"
            cases = [(f"日志置于{sep}{private}。", f"日志置于{sep}[本地路径]。") for sep in (":", "：", ": ")]
            cases += [(f"部署目录:{path}/infra。", "部署目录:[本地路径]。") for path in spellings]

        # 区分清洗后相同的事实，避免人工写入的摘要去重掩盖某一种输入。
        if not bracket_root:
            cases = [(f"{text} 样本 {i}。", f"{clean} 样本 {i}。") for i, (text, clean) in enumerate(cases)]
        cases.append((control, control))
        clean_rows = [clean for _, clean in cases]
        refs = [f"核对别名 {i} https://{host}{path}/infra。" for i, path in enumerate((*spellings, *variants))]
        if bracket_root:
            refs += [f"等价键 scope{variants[0]}。", f"核对别名 https://{host}{variants[0]}/infra。",
                     f"核对双斜杠 https://{host}/{variants[0]}/infra。"]
        for scope in (visible, "global", cached, clipped):
            args = ("--global",) if scope == "global" else ("--project", scope)
            for text, expected in cases:
                public_id = w.call("add", text, "--kind", "rule", *args)[0]["public_id"]
                self.assertEqual(w.query("SELECT body FROM facts WHERE public_id=?", (public_id,)), [(expected,)])
            if scope != cached:
                # 网址语法会保留路径片段，只能由已登记的真实目录身份拦截。
                for text in refs:
                    public_id = w.call("add", text, "--kind", "rule", *args)[0]["public_id"]
                    self.assertEqual(w.query("SELECT body FROM facts WHERE public_id=?", (public_id,)), [(text,)])

        note_bytes = 756 if url_boundaries else 768
        if bracket_root:
            count, remainder = divmod(717 - len(control.encode()) - len("。".encode()), 3)
            clipped_sentence = control + "缩" * count + "x" * remainder + "。"
            self.assertEqual(len(clipped_sentence.encode()), 717)
            long_note = clipped_sentence + "尾" * 13
        else:
            count, remainder = divmod(note_bytes - len(control.encode()), 3)
            clipped_sentence = control
            long_note = control + "缩" * count + "x" * remainder
        self.assertEqual(len(long_note.encode()), note_bytes)
        w.call("add", long_note, "--kind", "note", "--project", clipped)
        formal = {**PROJECT_BODY, "architecture": "\n".join(clean_rows), "open_items": "这是原样复用的正式栏目。"}
        update = "UPDATE briefs SET brief_json=? WHERE project_id=(SELECT id FROM projects WHERE project_key=?)"
        stale = {**formal, "open_items": refs[-2]} if variants else None
        stale_packets = []

        def respond(payload):
            """
            为缓存项目留下可与事实投影区分的真实正式简报。

            @param payload 本机回环服务收到的完整请求。
            @return 当前作用域的合约响应。
            """
            packet = request_body(payload)
            result = candidate(packet)
            if packet["project"] == cached:
                result["brief"] = formal
            return completion(result)

        with HTTPStub() as server:
            server.respond = respond
            w.configure(source=settings, distill={"provider": "openai_compatible",
                        "openai_compatible": {"base_url": server.base, "model": "fixture-model"}})
            for i, key in enumerate((cached, visible)):
                report = w.call("compact", "--project", key, "--force")[0]
                self.assertEqual((report["provider_calls"], report["fallback"]), (2 - i, 0))
                if i:
                    self.assertEqual(w.call("compact", "--global", "--force")[0]["provider_calls"], 1)
            packets = [request_body(entry[3]) for entry in server.requests]
            if stale is not None:
                # 复用存量正式简报时，等价路径不能借合法 URL 跳过身份校验。
                con.execute(update, (json.dumps(stale, ensure_ascii=False), cached))
                report = w.call("compact", "--global", "--force")[0]
                self.assertEqual((report["provider_calls"], report["fallback"]), (1, 0))
                stale_packets.append(request_body(server.requests[-1][3]))
                con.execute(update, (json.dumps(formal, ensure_ascii=False), cached))

        binary, capture = w.root / "fake-b3-qoder", w.root / "captured-b3-qoder.json"
        binary.write_bytes(f"#!{sys.executable} -B\n".encode() + (FIXTURES / "fake_qoder.py").read_bytes())
        binary.chmod(0o700)
        provider = {"provider": "qoder_cli", "qoder_cli": {"executable": str(binary), "model": "fixture-model"}}
        env = {"EMEM_FIXTURE_MODE": "success", "EMEM_FIXTURE_REPORT": str(capture)}
        for args, exclusions in ((("--project", visible), [*ignored, "id:global"]), (("--global",), ignored)):
            w.configure(source={**settings, "ignore_projects": exclusions}, distill=provider)
            report = w.call("compact", *args, "--force", env=env)[0]
            self.assertEqual((report["provider_calls"], report["fallback"]), (1, 0))
            packets.append(json.loads(capture.read_bytes())["stdin"])
        if bracket_root:
            con.execute(update, (json.dumps(stale, ensure_ascii=False), cached))
            report = w.call("compact", "--global", "--force", env=env)[0]
            self.assertEqual((report["provider_calls"], report["fallback"]), (1, 0))
            stale_packets.append(json.loads(capture.read_bytes())["stdin"])

        for packet in stale_packets:
            raw = json.dumps(packet, ensure_ascii=False)
            self.assertNotIn(alias.name, raw)
            self.assertNotIn(private, raw)
            projected = next(p["brief"] for p in packet["projects"] if p["project"] == cached)
            self.assertCountEqual(projected["architecture"].splitlines(), clean_rows)
            self.assertNotEqual(projected["open_items"], formal["open_items"])

        self.assertEqual([p["project"] for p in packets], [cached, "global", visible, "global", visible, "global"])
        for packet in packets:
            raw = json.dumps(packet, ensure_ascii=False).casefold()
            for forbidden in (private, alias.name, hidden, name):
                self.assertNotIn(forbidden.casefold(), raw)
            self.assertCountEqual([fact["text"] for fact in packet["facts"]], clean_rows)
            if packet["scope"] == "global":
                briefs = {p["project"]: p["brief"] for p in packet["projects"]}
                self.assertEqual(briefs[cached], formal)
                self.assertCountEqual(briefs[clipped]["architecture"].splitlines(), clean_rows)
                self.assertEqual(briefs[clipped]["position"], clipped_sentence)
                self.assertIn(control, clipped_sentence)

    def test_generic_and_quoted_file_references_no_longer_require_exact_citation(self):
        """
        泛扩展名和带空格的相对路径允许写入，行号保留，合法淘汰仍原子提交。

        @return 无。
        """
        references = ("`fresh.xyz#L5`", "`archive.tar.gz#L10-L18`", "`local file.xyz`", "`fresh.xyz:5`",
                      "`fresh.csv:12`", "`fresh.vue`", "fresh.xyz#L5", "config.toml:12", " config.toml:12", " `config.toml:12`")
        self._assert_file_reference_acceptance(references)

    def test_colon_and_quoted_coordinate_references_keep_plain_text(self):
        """
        冒号、行列后缀和行内代码不使正常相对引用退回本地规则。

        @return 无。
        """
        references = (":fresh.xyz#L5", ":fresh.xyz:5", ":fresh.xyz:5:7", "`fresh.py:12:3`", "`fresh.xyz:5:7`",
                      "`检查 fresh.xyz:5:7`", "`检查 (fresh.xyz:5:7) 后确认`", ":config.toml#L5", ":config.toml:12")
        self._assert_file_reference_acceptance(references)

    def test_url_and_unicode_filename_references_keep_plain_text(self):
        """
        普通 URL、嵌套括号和中文相对文件名可以与真实淘汰一起提交。

        @return 无。
        """
        prefix = "参考(https://example.invalid/a/b)复核:"
        references = (f"{prefix}fresh.xyz#L5", f"{prefix}fresh.py:12", "复核:新建.py:12", "复核:新建.xyz#L5",
                      "复核:新建.py", "复核 新建2026.xyz:5:7", f"{prefix}config.toml:12", "复核:中文配置.toml:12",
                      "复核《新建.py:12》", "复核《新建.xyz#L5》", "复核:新建.xyz：12", "参考 https://example.invalid/a/(b(c))/d")
        self._assert_file_reference_acceptance(references, prefix="", additional_file="中文配置.toml")

    def _assert_file_reference_acceptance(self, references, *, prefix="复核", additional_file=None):
        """
        用独立库和真实自动事实验证候选正文、淘汰及索引提交。

        @param references 模型输出中可接受的普通文件和 URL 引用。
        @param prefix 各候选统一前缀；候选已有上下文时传空字符串。
        @param additional_file 来源事实中的额外完整文件名。
        @return 无。
        """
        cases = [f"{prefix}{ref}。" for ref in references]
        file_facts = ["发布必须核对 config.toml。"]
        if additional_file:
            file_facts.append(f"发布必须核对 {additional_file} 和 fixture_unicode。")
        texts = (*file_facts, *(f"发布必须核对独立字段 fixture_{i}。" for i in range(8 - len(file_facts))))
        statements = ("SELECT rowid,text FROM facts_fts ORDER BY rowid", "SELECT rowid,grams FROM facts_cjk_fts ORDER BY rowid",
                      "SELECT fact_id,entity FROM fact_entities ORDER BY fact_id,entity")

        with HTTPStub() as server:
            for position in cases:
                with self.subTest(position=position), tempfile.TemporaryDirectory(dir=self.ws.tmp) as directory:
                    w = TemporaryWorkspace(Path(directory))
                    w.call("init")
                    cfg = w.configure()
                    source = T3Fixture(w.source, w.project)
                    with closing(source.con), closing(connect_write(cfg.db)) as con:
                        project = self.record_source(con, cfg, source, texts)
                    key = project["project_key"]
                    ordered = w.query("SELECT id,body,kind,origin FROM facts ORDER BY occurred_at,recorded_at,id")
                    self.assertCountEqual([row[1] for row in ordered], texts)
                    self.assertEqual([row[2:] for row in ordered], [("rule", "rule_only")] * 8)
                    old, new = ordered[0], ordered[-1]
                    ids = {row[0] for row in ordered}
                    indexes = [w.query(sql) for sql in statements]
                    for entries in indexes:
                        self.assertEqual({row[0] for row in entries}, ids)
                    self.assertIn("config.toml", {entity for _, entity in indexes[2]})

                    def respond(payload):
                        """
                        用实发别名绑定本来合法的淘汰，只改变待核验的项目定位。

                        @param payload 真实 loopback 请求。
                        @return 候选正文与可确认用量的响应。
                        """
                        packet = request_body(payload)
                        if packet["scope"] == "global":
                            return completion(candidate(packet))
                        aliases = {fact["text"]: fact["id"] for fact in packet["facts"]}
                        result = candidate(packet, [{"old_id": aliases[old[1]], "replaced_by": aliases[new[1]]}])
                        result["brief"] = {**PROJECT_BODY, "position": position}
                        return completion(result)

                    server.respond = respond
                    w.configure(distill={"provider": "openai_compatible",
                                "openai_compatible": {"base_url": server.base, "model": "fixture-model"}})
                    before = len(server.requests)
                    report = w.call("compact", "--project", key, "--force")[0]
                    packets = [request_body(entry[3]) for entry in server.requests[before:]]
                    self.assertEqual([p["scope"] for p in packets], ["project", "global"])
                    self.assertEqual(packets[0]["max_retirements"], 2)
                    self.assertCountEqual([f["text"] for f in packets[0]["facts"]], texts)
                    brief = w.call("brief", "--project", key)[0]
                    result = report["provider_calls"], report["retired"], report["fallback"], report["reasons"]
                    relations = w.query("SELECT old_id,replaced_by FROM fact_retirements")
                    active = w.query("SELECT count(*) FROM facts WHERE status='active'")
                    self.assertEqual(result, (2, 1, 0, {}))
                    self.assertEqual((brief["mode"], brief["brief"]["position"]), ("external", position))
                    self.assertEqual((active, relations), ([(7,)], [(old[0], new[0])]))
                    self.assertEqual([w.query(sql) for sql in statements],
                                     [[row for row in entries if row[0] != old[0]] for entries in indexes])
                    view = w.home / "views" / "projects" / key / "BRIEF.md"
                    shown = view.read_text(encoding="utf-8")
                    for marker in "`#()":
                        shown = shown.replace("\\" + marker, marker)
                    self.assertIn(position, shown)

    def test_b1_04_sent_stage_one_checks_live_sources_outside_the_business_transaction(self):
        """
        在首笔请求期间删除线程、改名命中原有黑名单或更换允许根，保留用量但不提交旧证据。

        @return 无。
        """
        w = self.ws
        _, con = self.memory()
        source = self.source()
        denied_title = "只允许在本地查看的工程"
        source_settings = {"ignore_projects": ["name:" + denied_title]}
        read_thread = T3SQLiteAdapter.read_thread
        with HTTPStub() as server:
            settings = {"provider": "openai_compatible", "openai_compatible": {"base_url": server.base, "model": "fixture-model"}}
            cfg = w.configure(source=source_settings, distill=settings)
            for action in ("delete", "rename", "roots"):
                with self.subTest(action=action):
                    pid, thread = "live-" + action, "session-" + action
                    root = w.project / pid
                    root.mkdir()
                    tick = now_ms()
                    source.add_project(pid, root, "允许外发的合成工程")
                    source.thread(thread, at=tick - 1_500_000, project=pid, text="发布必须核对真人签署的记录。")
                    scan(con, cfg, tick)
                    self.assertEqual(scan(con, cfg, tick + 1)["queued"], 1)
                    checks, initial_requests = [], len(server.requests)

                    def respond(payload):
                        """
                        用独立来源连接在请求返回前提交变化，仍返回有效候选与确认用量。

                        @param payload 本轮已经实际抵达的请求。
                        @return 含实际用量的合规蒸馏响应。
                        """
                        evidence_id = request_body(payload)["evidence"][0]["id"]
                        if action == "roots":
                            w.configure(source={**source_settings, "local_roots": [str(w.user)]}, distill=settings)
                        else:
                            with closing(sqlite3.connect(w.source, isolation_level=None)) as source_con:
                                if action == "delete":
                                    source_con.execute("UPDATE orchestration_v2_projection_threads SET deleted_at=? WHERE thread_id=?",
                                                       (t3_time(tick + 2), thread))
                                else:
                                    source_con.execute("UPDATE projection_projects SET title=? WHERE project_id=?", (denied_title, pid))
                        return completion({"facts": [{"kind": "rule", "text": "模型候选不应成为可查事实。",
                                                       "evidence_ids": [evidence_id]}]}, usage=(53, 11))

                    def checked_read(adapter, project, thread_id):
                        """
                        观察受保护读取的事务边界和绑定设置，不替换任何真实来源行为。

                        @param adapter 生产路径实际创建的来源适配器。
                        @param project 待复核的项目身份与根目录。
                        @param thread_id 已固定的会话来源标识。
                        @return 实际受保护读取返回的结果。
                        """
                        self.assertFalse(con.in_transaction)
                        self.assertEqual(thread_id, thread)
                        checks.append((len(server.requests) - initial_requests, tuple(map(str, adapter.settings["local_roots"]))))
                        return read_thread(adapter, project, thread_id)

                    server.respond = respond
                    with patch.object(T3SQLiteAdapter, "read_thread", checked_read):
                        report = distill(con, cfg, tick + 2, clock=lambda: tick + 2)
                    before = tuple(map(str, cfg.source["local_roots"]))
                    after = (str(w.user),) if action == "roots" else before
                    self.assertEqual(checks, [(0, before), (1, after)])
                    self.assertEqual(len(server.requests) - initial_requests, 1)
                    self.assertEqual((report["provider_calls"], report["obsolete"], report["fallback"], report["facts_created"],
                                      report["reasons"]), (1, 1, 0, 0, {"snapshot_changed": 1}))
                    self.assertEqual(w.query("""
                        SELECT j.state,j.reason,s.state,s.stable,u.state,u.used_in,u.used_out,u.error_code
                        FROM usage_ledger u JOIN distill_jobs j ON j.id=u.job_id JOIN sessions s ON s.id=j.session_id
                        WHERE s.thread_id=?
                        """, (thread,)), [("obsolete", "snapshot_changed", "watch", 0, "settled", 53, 11, "snapshot_changed")])
                    self.assertEqual(w.query("SELECT count(*) FROM facts"), [(0,)])
                    self.assertEqual(w.call("recent")[0]["items"], [])

    def test_provisional_count_and_exact_interval_follow_fact_sets(self):
        """
        独立核对 9/10 条、首次豁免、2 小时冷却和首次 24 小时间隔的毫秒边界。

        @return 无。
        """
        cfg, con = self.memory()
        project = self.project(con, "alpha")
        pid = project["id"]
        self.add(con, cfg, project, *(f"首批规则{i}" for i in range(9)))
        first = self.run_compact(con, cfg, selected=pid)
        self.assertEqual([i["trigger"] for i in first["items"]], ["changed", "initial"])
        self.assertEqual((first["provisional"], first["refreshed"], first["items"][0]["new_active"]), (1, 1, 9))
        self.assertEqual(self.ws.query("SELECT count(*) FROM brief_baseline"), [(0,)])
        snapshot = self.ws.snapshot()
        self.assertEqual(self.run_compact(con, cfg, TICK + 1, selected=pid)["provisional"], 0)
        self.assertEqual(self.ws.snapshot(), snapshot)

        start = TICK + 2
        self.add(con, cfg, project, "第十项独立规则", at=start)
        formal = self.run_compact(con, cfg, start, selected=pid)
        self.assertEqual([i["trigger"] for i in formal["items"]], ["count", "not_due"])
        self.assertEqual((formal["refreshed"], formal["provider_calls"]), (1, 0))
        self.add(con, cfg, project, *(f"下一批规则{i}" for i in range(10)), at=start + 1)
        before = self.ws.query("SELECT * FROM briefs WHERE project_id=?", (pid,))
        cutoff = start + 7_200_000
        for offset, expected in ((-1, "not_due"), (0, "count"), (1, "count")):
            preview = self.run_compact(con, cfg, cutoff + offset, selected=pid, dry_run=True)["items"][0]
            self.assertEqual((preview["trigger"], preview["new_active"]), (expected, 10))
        wait = self.run_compact(con, cfg, cutoff - 1, selected=pid)
        self.assertEqual((wait["refreshed"], wait["provisional"]), (0, 0))
        self.assertEqual(self.ws.query("SELECT * FROM briefs WHERE project_id=?", (pid,)), before)
        self.assertEqual(self.run_compact(con, cfg, cutoff, selected=pid)["items"][0]["action"], "local")

        interval = self.project(con, "first-interval")
        self.add(con, cfg, interval, "独立时间门槛事实", at=cutoff)
        for offset, expected in ((-1, "changed"), (0, "interval"), (1, "interval")):
            preview = self.run_compact(con, cfg, cutoff + DAY + offset, selected=interval["id"], dry_run=True)
            self.assertEqual(preview["items"][0]["trigger"], expected)
        self.assertEqual(self.run_compact(con, cfg, cutoff + DAY, selected=interval["id"])["items"][0]["trigger"], "interval")
        self.assertEqual(self.run_compact(con, cfg, cutoff + 32 * DAY, selected=pid)["items"][0]["trigger"], "not_due")
        self.assertEqual(self.ws.query("SELECT count(*) FROM usage_ledger"), [(0,)])

    def test_only_valid_facts_count_at_exact_day_after_formal_refresh(self):
        """
        旧基线遇到各类失效版本和单条有效新增时，精确按正式时间过 24 小时。

        @return 无。
        """
        cfg, con = self.memory()
        project = self.project(con, "valid-only")
        pid = project["id"]
        self.add(con, cfg, project, "持续生效的初始规则")
        self.run_compact(con, cfg, selected=pid, force=True)
        statuses = ("candidate", "review", "expired", "revoked", "deleted", "superseded")
        for i, status in enumerate(statuses):
            con.execute("""
                INSERT INTO facts(public_id,project_id,kind,status,origin,body,digest,occurred_at,valid_from,recorded_at)
                VALUES(?,?,'rule',?,'rule_only',?,?,?,?,?)
                """, (f"f_ignored_{i}", pid, status, f"不可用标记{i}", f"ignored-{i}", TICK, TICK, TICK))
        self.add(con, cfg, project, "单独一条现行新增约定", at=TICK + 1)
        before = self.run_compact(con, cfg, TICK + DAY - 1, selected=pid)
        self.assertEqual((before["items"][0]["active_facts"], before["items"][0]["new_active"], before["due"]), (2, 1, 0))
        report = self.run_compact(con, cfg, TICK + DAY, selected=pid)
        self.assertEqual((report["items"][0]["trigger"], report["provider_calls"]), ("interval", 0))
        payload, = self.ws.query("SELECT brief_json FROM briefs WHERE project_id=?", (pid,))
        self.assertNotIn("不可用标记", payload[0])
        self.assertIn("单独一条现行新增约定", payload[0])
        self.assertEqual(self.ws.query("SELECT count(*) FROM brief_baseline WHERE project_id=?", (pid,)), [(2,)])

    def test_global_midnight_obeys_configured_zone_and_actual_commit_time(self):
        """
        UTC 日期未变、夏令时短日和系统时区均按本地午夜判断，不按固定 24 小时判断。

        @return 无。
        """
        _, con = self.memory()
        overall = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        cases = (("Asia/Shanghai", datetime(2026, 1, 1, 16, tzinfo=UTC), 1),
                 ("America/New_York", datetime(2026, 3, 9, 4, tzinfo=UTC), 23 * 3_600_000),
                 ("local", datetime(2026, 3, 10, 7, tzinfo=UTC), 1))
        try:
            with patch.dict(os.environ, {"TZ": "America/Los_Angeles"}):
                time.tzset()
                for i, (zone, when, elapsed) in enumerate(cases):
                    with self.subTest(zone=zone):
                        cfg = self.ws.configure(general={"timezone": zone})
                        midnight = int(when.timestamp() * 1000)
                        start = midnight - elapsed
                        self.add(con, cfg, overall, f"合成长期偏好 {i}。", at=start, kind=Kind.PREFERENCE)
                        seeded = self.run_compact(con, cfg, start, selected=1, force=bool(i))
                        self.assertEqual(seeded["items"][0]["trigger"], "force" if i else "initial")
                        self.assertEqual(self.run_compact(con, cfg, midnight, selected=1)["items"][0]["trigger"], "not_due")
                        self.add(con, cfg, overall, f"新增全局偏好 {i}。", at=midnight - 1, kind=Kind.PREFERENCE)
                        before = self.ws.snapshot()
                        self.assertEqual(self.run_compact(con, cfg, midnight - 1, selected=1)["items"][0]["trigger"], "not_due")
                        preview = self.run_compact(con, cfg, midnight, selected=1, dry_run=True)["items"][0]
                        self.assertEqual((preview["trigger"], preview["planned_action"]), ("daily", "local"))
                        self.assertEqual(self.ws.snapshot(), before)
                        actual = compact(con, cfg, midnight, selected=1, clock=lambda: midnight + 12)["items"][0]
                        self.assertEqual((actual["trigger"], actual["action"]), ("daily", "local"))
                        self.assertEqual(self.ws.query("SELECT last_compacted_at FROM briefs WHERE project_id=1"), [(midnight + 12,)])
                        self.add(con, cfg, overall, f"同日第二条变化 {i}。", at=midnight + 13, kind=Kind.PREFERENCE)
                        for now in (midnight + 13, midnight - 1):
                            self.assertEqual(self.run_compact(con, cfg, now, selected=1)["items"][0]["trigger"], "not_due")
        finally:
            time.tzset()

    def test_global_daily_ignores_ordinary_project_input_and_legacy_hash_upgrade(self):
        """
        指纹升级和仍活跃项目的普通新增不触发全局；活跃集合和画像各自独立触发。

        @return 无。
        """
        cfg, con = self.memory()
        project = self.project(con, "material-one")
        self.add(con, cfg, project, "已有项目长期规则。")
        self.run_compact(con, cfg, selected=1)
        con.execute("UPDATE briefs SET source_hash=? WHERE project_id=1", ("0" * 64,))
        saved = self.ws.query("SELECT * FROM briefs WHERE project_id=1")
        self.add(con, cfg, project, "只增加项目里的普通观察。", at=TICK + 1, kind=Kind.NOTE)
        self.assertEqual(self.run_compact(con, cfg, TICK + DAY, selected=1)["items"][0]["trigger"], "not_due")
        self.assertEqual(self.ws.query("SELECT * FROM briefs WHERE project_id=1"), saved)

        newcomer = self.project(con, "material-two")
        self.add(con, cfg, newcomer, "仅新项目进入活跃集合。", at=TICK + DAY + 1, kind=Kind.NOTE)
        self.assertEqual(self.run_compact(con, cfg, TICK + DAY + 1, selected=1)["items"][0]["trigger"], "daily")
        self.add(con, cfg, project, "长期使用合成工具。", at=TICK + DAY + 2, kind=Kind.PREFERENCE)
        self.assertEqual(self.run_compact(con, cfg, TICK + 2 * DAY, selected=1)["items"][0]["trigger"], "daily")
        self.assertEqual(self.ws.query("SELECT * FROM brief_baseline"), [])

    def test_existing_formal_briefs_survive_same_input_failures_and_cooldown(self):
        """
        两级正式正文、基线、Markdown 字节和修订保持不变；冷却预演与实跑一致。

        @return 无。
        """
        from tests.support import file_stamp

        local, con = self.memory()
        p = self.project(con, "cooldown-two-scopes")
        overall = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        self.add(con, local, p, "初次项目规则。")
        self.add(con, local, overall, "初次全局偏好。", kind=Kind.PREFERENCE)
        with HTTPStub() as server:
            cfg = self.external(server)
            server.respond = valid_response
            self.assertEqual(self.run_compact(con, cfg, force=True)["refreshed"], 2)
            at = TICK + DAY
            self.add(con, cfg, p, *(f"下一份项目材料 {i}。" for i in range(10)), at=at)
            self.add(con, cfg, overall, "下一份全局画像。", at=at, kind=Kind.PREFERENCE)
            render_all(con, cfg, at)
            paths = sorted(cfg.home.glob("views/**/BRIEF.md"))
            self.assertEqual(len(paths), 2)
            timestamps = [file_stamp(path) for path in paths]
            queries = ("SELECT * FROM briefs ORDER BY project_id", "SELECT * FROM brief_baseline ORDER BY 1,2",
                       "SELECT * FROM view_state")
            saved = [self.ws.query(sql) for sql in queries]

            server.respond = lambda _: completion("{invalid")
            for now in (at, at + 1):
                report = self.run_compact(con, cfg, now)
                self.assertEqual((report["provider_calls"], report["refreshed"], report["fallback"], report["retired"]), (2, 0, 0, 0))
                self.assertEqual([(i["action"], i["reason"]) for i in report["items"]], [("skip", "E_CANDIDATE_INVALID")] * 2)
                self.assertEqual(report["filtered_reasons"], {"json_invalid": 2})
            done = self.ws.query("SELECT state,used_in,used_out,error_code FROM usage_ledger ORDER BY id")
            self.assertEqual(done[2:], [("settled", 42, 7, "E_CANDIDATE_INVALID:json_invalid")] * 4)
            snapshot = self.ws.snapshot()
            for dry in (True, False):
                cooled = self.run_compact(con, cfg, at + 2, dry_run=dry)
                self.assertEqual((cooled["due"], cooled["provider_calls"], cooled["reasons"]), (2, 0, {"candidate_cooldown": 2}))
                actions = "planned_action" if dry else "action"
                self.assertEqual([i[actions] for i in cooled["items"]], ["skip", "skip"])
                if dry:
                    self.assertEqual(cooled["estimated_provider_calls"], 0)
                self.assertEqual(self.ws.snapshot(), snapshot)
            self.assertEqual([self.ws.query(sql) for sql in queries], saved)
            render_all(con, cfg, at + 2)
            self.assertEqual([file_stamp(path) for path in paths], timestamps)
            self.assertEqual(BudgetManager(con, cfg).circuit_state(at + 2, model="fixture-model")["failures"], 0)

            forced = self.run_compact(con, cfg, at + 3, selected=p["id"], force=True)
            self.assertEqual([(i["trigger"], i["action"], i["reason"]) for i in forced["items"]],
                             [("force", "skip", "E_CANDIDATE_INVALID"), ("daily", "skip", "candidate_cooldown")])
            self.assertEqual((forced["provider_calls"], len(server.requests)), (1, 7))
            self.assertEqual(self.ws.query(queries[0])[0], saved[0][0])

    def test_external_body_requires_explicit_scope_force_to_change_to_rule_only(self):
        """
        切为本地规则后，项目和全局只在各自收到强刷时替换已有外部正文。

        @return 无。
        """
        cfg, con = self.memory()
        project = self.project(con, "scope-force")
        overall = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        self.add(con, cfg, project, "初次项目规范。")
        with HTTPStub() as server:
            server.respond = valid_response
            external = self.external(server)
            self.assertEqual(self.run_compact(con, external, force=True)["provider_calls"], 2)
            at = TICK + DAY
            cfg = self.ws.configure()
            self.add(con, cfg, project, *(f"项目新增规范{i}。" for i in range(10)), at=at)
            self.add(con, cfg, overall, "需要更新的全局偏好。", at=at, kind=Kind.PREFERENCE)
            sql = "SELECT * FROM briefs ORDER BY project_id"
            saved = self.ws.query(sql)
            for dry in (True, False):
                denied = self.run_compact(con, cfg, at, dry_run=dry)
                self.assertEqual((denied["due"], denied["reasons"], denied["refreshed"]), (2, {"external_preserved": 2}, 0))
                self.assertEqual(self.ws.query(sql), saved)
            forced = self.run_compact(con, cfg, at + 1, selected=project["id"], force=True)
            self.assertEqual([(i["trigger"], i["action"]) for i in forced["items"]], [("force", "local"), ("daily", "skip")])
            self.assertEqual(self.ws.query(sql)[0], (*saved[0][:-1], 1))
            final = self.run_compact(con, cfg, at + 2, selected=1, force=True)
            self.assertEqual((final["selected"], final["items"][0]["action"], len(server.requests)), (1, "local", 2))

    def test_failed_primary_and_backup_keep_formal_project_then_backup_can_replace(self):
        """
        双模型失败只结算实际调用，备选得到合法结果后仍按外部模式正式替换。

        @return 无。
        """
        cfg, con = self.memory()
        project = self.project(con, "keep-through-backup")
        self.add(con, cfg, project, "已经整理的项目规则。")
        with HTTPStub() as server:
            server.respond = valid_response
            external = self.ws.configure(distill={"provider": "openai_compatible", "openai_compatible": {
                "base_url": server.base, "compact_model": "fixture-primary", "compact_fallback_model": "fixture-backup"}})
            self.assertEqual(self.run_compact(con, external, force=True)["provider_calls"], 2)
            saved = self.ws.query("SELECT * FROM briefs ORDER BY project_id")
            self.add(con, external, project, "首轮失败后的整理材料。", at=TICK + 1)
            server.status = 503
            failed = self.run_compact(con, external, TICK + 1, selected=project["id"], force=True)
            first = failed["items"][0]
            self.assertEqual((first["action"], first["reason"], failed["provider_calls"], failed["fallback"]),
                             ("skip", "E_PROVIDER_HTTP", 2, 0))
            self.assertEqual(self.ws.query("SELECT * FROM briefs ORDER BY project_id"), saved)
            self.assertEqual(self.ws.query("SELECT model,state,error_code FROM usage_ledger ORDER BY id")[-2:],
                             [("fixture-primary", "unknown", "E_PROVIDER_HTTP"), ("fixture-backup", "unknown", "E_PROVIDER_HTTP")])

            self.add(con, external, project, "新的项目整理材料。", at=TICK + 2)
            server.status = 200
            success = self.run_compact(con, external, TICK + 2, selected=project["id"], force=True)
            self.assertEqual((success["items"][0]["action"], success["provider_calls"], server.requests[-1][3]["model"]),
                             ("external", 1, "fixture-backup"))
            self.assertEqual(self.ws.query("SELECT mode FROM briefs WHERE project_id=?", (project["id"],)), [("external",)])

    def test_global_inputs_and_pending_resume_after_project_commit(self):
        """
        全局仅计偏好规范，并能接续已提交项目而未提交全局的中断。

        @return 无。
        """
        cfg, con = self.memory()
        g = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        p = self.project(con, "beta")
        self.add(con, cfg, p, "未届期项目输入")
        self.add(con, cfg, g, *(f"全局备注 {i}" for i in range(5)), kind=Kind.NOTE)
        self.assertEqual(self.run_compact(con, cfg, selected=1, force=True)["items"][0]["new_active"], 0)
        self.add(con, cfg, g, "长期偏好仅一条", at=TICK + 1, kind=Kind.PREFERENCE)
        full = "SELECT * FROM briefs WHERE project_id=1"
        old, = self.ws.query(full)
        same_day = self.run_compact(con, cfg, TICK + 2, selected=p["id"], force=True)
        self.assertEqual([i["trigger"] for i in same_day["items"]], ["force", "not_due"])
        self.assertEqual(self.ws.query(full), [(*old[:-1], 1)])
        self.assertEqual(self.ws.query("SELECT count(*) FROM brief_baseline WHERE project_id=?", (p["id"],)), [(1,)])

        con.execute("CREATE TRIGGER fail_global BEFORE UPDATE OF brief_json ON briefs WHEN NEW.project_id=1 AND NEW.brief_json IS NOT NULL BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with closing(connect_write(cfg.db)) as reopened:
            with self.assertRaises(EmemError) as failure:
                self.run_compact(reopened, cfg, TICK + DAY, selected=1)
            self.assertEqual(failure.exception.code, "E_STORAGE")
            failed, = failure.exception.details["compact"]["items"]
            self.assertEqual((failed["trigger"], failed["action"], failed["reason"]), ("daily", "skip", "E_STORAGE"))
            self.assertEqual(self.ws.query(full), [(*old[:-1], 1)])
            self.assertEqual(self.ws.query("SELECT count(*) FROM brief_baseline WHERE project_id=1"), [(0,)])
            reopened.execute("DROP TRIGGER fail_global")
            recovered = self.run_compact(reopened, cfg, TICK + DAY + 1)
        self.assertEqual([i["action"] for i in recovered["items"]], ["skip", "local"])
        self.assertEqual(self.ws.query("SELECT pending_global FROM briefs WHERE project_id=1"), [(0,)])
        self.assertEqual(self.ws.query("SELECT count(*) FROM brief_baseline WHERE project_id=1"), [(1,)])

    def test_http_global_workstreams_sort_any_valid_subset_and_filter_invalid_entries(self):
        """
        实发项目键可有缺口，重复或未知项独立过滤；无任何有效正文才回退。

        @return 无。
        """
        local, con = self.memory()
        projects = [self.project(con, f"prefix-{i}") for i in range(3)]
        for i, p in enumerate(projects):
            self.add(con, local, p, f"合格规则 {i}", at=TICK - i)
        keys = [p["project_key"] for p in projects]
        with HTTPStub() as server:
            cfg = self.external(server)
            cases = (((2, 1, 0), keys, {}), ((1, 0), keys[:2], {}), ((0, 2), [keys[0], keys[2]], {}),
                     ((0, 0), keys[:1], {"invalid_workstream": 1}), ((0, 3), keys[:1], {"invalid_workstream": 1}),
                     ((0, 0, 1, 2), keys, {"invalid_workstream": 1}), ((3,), keys, {"invalid_workstream": 1, "schema_invalid": 1}))
            for i, (indexes, expected, filtered) in enumerate(cases):
                before = self.ws.query("SELECT * FROM briefs WHERE project_id=1")
                def respond(payload):
                    """
                    用本次实际请求的匿名键构造指定保留集合。

                    @param payload 本机伪服务收到的请求。
                    @return 本轮合成模型结果。
                    """
                    packet = request_body(payload)
                    self.assertEqual([p["project"] for p in packet["projects"]], keys)
                    result = candidate(packet)
                    legal = result["brief"]["workstreams"]
                    result["brief"]["workstreams"] = [legal[j] if j < 3 else {"project": "p_unknown", "summary": "没有依据"}
                                                       for j in indexes]
                    return completion(result)

                server.respond = respond
                result = self.run_compact(con, cfg, TICK + i, selected=1, force=True)
                with self.subTest(indexes=indexes):
                    self.assertEqual((result["provider_calls"], len(server.requests)), (1, i + 1))
                    (stored, mode, limited), = self.ws.query("SELECT brief_json,mode,limited FROM briefs WHERE project_id=1")
                    invalid = "schema_invalid" in filtered
                    self.assertEqual(mode, "external")
                    self.assertEqual(result["items"][0]["action"], "skip" if invalid else "external")
                    self.assertEqual(result["reasons"], {"E_CANDIDATE_INVALID": 1} if invalid else {})
                    self.assertEqual(result["filtered_reasons"], filtered)
                    if invalid:
                        self.assertEqual(self.ws.query("SELECT * FROM briefs WHERE project_id=1"), before)
                    self.assertEqual([r["project"] for r in json.loads(stored)["workstreams"]], expected)
                    self.assertEqual(bool(limited), len(expected) < len(keys))

    def test_http_global_normalizes_workstream_map_and_preference_lines(self):
        """
        全局请求明确规范 JSON，非规范回包中的有效主线和画像仍能按近期顺序落库。

        @return 无。
        """
        local, con = self.memory()
        projects = [self.project(con, f"alternate-{i}") for i in range(4)]
        for i, project in enumerate(projects):
            self.add(con, local, project, f"合格规则 {i}", at=TICK - i)
        global_project = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        self.add(con, local, global_project, "偏好一", "偏好二", kind=Kind.PREFERENCE)
        newest, older, invalid, empty = (project["project_key"] for project in projects)

        with HTTPStub() as server:
            cfg = self.external(server)
            server.body = completion({"retirements": [], "brief": {
                "preferences": ["偏好一", "偏好二"],
                "workstreams": {older: {"summary": "次新项目主线。"}, newest: "最新项目主线。",
                                "p_unknown": "未知项目主线。", invalid: 123, empty: ""},
            }})
            result = self.run_compact(con, cfg, selected=1, force=True)
            self.assertEqual((result["provider_calls"], len(server.requests)), (1, 1))
            prompt = server.requests[0][3]["messages"][0]["content"]
            self.assertIn(
                '全局只返回严格 JSON：{"retirements":[],"brief":{"preferences":"文本","workstreams":[{"project":"项目匿名键","summary":"摘要"}]}}；'
                'preferences 为单个字符串，workstreams 为对象数组（每项固定键 project 与 summary），近期优先。', prompt,
            )
        (stored, mode, limited), = self.ws.query("SELECT brief_json,mode,limited FROM briefs WHERE project_id=1")
        self.assertEqual((mode, limited, result["reasons"], result["filtered_reasons"]),
                         ("external", 1, {}, {"invalid_workstream": 3}))
        self.assertEqual(json.loads(stored), {"preferences": "偏好一\n偏好二", "workstreams": [
            {"project": newest, "summary": "最新项目主线。"}, {"project": older, "summary": "次新项目主线。"},
        ]})

    def test_v031_ac06_b0_01_b1_01_visible_names_are_blocked_only_as_identities(self):
        """
        捕获两种适配器的事实与全局投影，显式命名及引号变体不出包，普通词放行。

        @return 无。
        """
        w = self.ws
        local, con = self.memory()
        p = self.project(con, "words-target")
        for i, name in enumerate(("测试", "日常", "个人", "星河", "Atlas")):
            alias_project = self.project(con, f"words-{i}")
            con.execute("UPDATE projects SET name=? WHERE id=?", (name, alias_project["id"]))
        normal = ("回归测试通过。", "日常工作记录已复核。", "名为 AtlasEnterprise 的项目必须复核。",
                  "项目的名字是《AtlasEnterprise》。")
        profile = "我长期使用个人设备。"
        forbidden = ("项目名为测试", "项目名 日常", "个人 项目", "项目名叫星河。", "项目名称叫‘星河’。",
                     "名为星河的项目必须复核。", "项目名称叫「Atlas」。", "名为 `Atlas` 的项目必须复核。",
                     "项目名叫做星河。", "项目的名称是 星河。", "项目名字是星河。", "项目名为《星河》。",
                     "项目的名称： “星河”。", '项目名字: "Atlas"。', "项目的名字叫做 'Atlas'。", "名为《星河》的项目需要复查。")
        self.add(con, local, p, *normal, *forbidden)
        self.add(con, local, p, profile, kind=Kind.PREFERENCE)
        with HTTPStub() as server:
            server.respond = valid_response
            cfg = self.external(server)
            self.assertEqual(self.run_compact(con, cfg, selected=p["id"], force=True)["provider_calls"], 2)
            packets = [request_body(request[3]) for request in server.requests]

        binary, report = w.root / "fake-qoder", w.root / "captured-qoder.json"
        binary.write_bytes(f"#!{sys.executable} -B\n".encode() + (FIXTURES / "fake_qoder.py").read_bytes())
        binary.chmod(0o700)
        settings = {"provider": "qoder_cli", "qoder_cli": {"executable": str(binary), "model": "fixture-model"}}
        env = {"EMEM_FIXTURE_MODE": "success", "EMEM_FIXTURE_REPORT": str(report)}
        for scope in (("--project", p["project_key"]), ("--global",)):
            w.configure(distill=settings, source={"ignore_projects": ["id:global"]} if scope[0] == "--project" else {})
            self.assertEqual(w.call("compact", "--force", *scope, env=env)[0]["provider_calls"], 1)
            observed = json.loads(report.read_bytes())
            self.assertIn("近期优先", observed["argv"][observed["argv"].index("--system-prompt") + 1])
            packets.append(observed["stdin"])

        self.assertEqual([r["scope"] for r in packets], ["project", "global", "project", "global"])
        for packet in packets:
            raw = json.dumps(packet, ensure_ascii=False)
            for text in (*forbidden, '"project_id"', '"external_id"', '"project_name"', '"root"', p["external_id"]):
                self.assertNotIn(text, raw)
            if packet["scope"] == "global":
                self.assertEqual([r["text"] for r in packet["facts"]], [profile])
                project = packet["projects"][0]
                self.assertEqual(set(project), {"project", "brief", "latest_at"})
                self.assertCountEqual(project["brief"]["architecture"].splitlines(), (*normal, profile))
            else:
                self.assertEqual({r["text"] for r in packet["facts"]}, {*normal, profile})

    def test_stage_one_paraphrased_preference_reaches_search_show_and_both_global_views(self):
        """
        真实 HTTP 生成的转述和同批决策均以外部来源保存；画像可进入本地和外部全局第一栏。

        @return 无。
        """
        from easy_memory.search import search, show

        cfg, con = self.memory()
        source = self.source()
        preference = "回复应先给结论，随后展开细节。"
        decision = "本轮使用 SQLite 保存记录。"
        source.thread(text="平时我喜欢直接先看结论再看细节。决定用 SQLite 存记录。")
        scan(con, cfg, TICK)
        scan(con, cfg, TICK + 1)
        with HTTPStub() as server:
            def respond(payload):
                """
                蒸馏回复真实引用，整理读取实际画像并返回自然归纳。

                @param payload 本机伪服务收到的两阶段 HTTP 请求。
                @return 合成供应商响应。
                """
                pack = request_body(payload)
                if pack["schema"] == 1:
                    self.assertIn("自然转述", payload["messages"][0]["content"])
                    user = next(e["id"] for e in pack["evidence"] if e["role"] == "user")
                    assistant = next(e["id"] for e in pack["evidence"] if e["role"] == "assistant")
                    return completion({"facts": [{"kind": "preference", "text": preference, "evidence_ids": [user, assistant]},
                                                 {"kind": "decision", "text": decision, "evidence_ids": [user]}]})
                self.assertEqual([f["text"] for f in pack["facts"]], [preference])
                answer = candidate(pack)
                answer["brief"]["preferences"] = "沟通时结论先行。"
                return completion("```json\n" + json.dumps(answer, ensure_ascii=False) + "\n```")

            server.respond = respond
            cfg = self.external(server)
            report = distill(con, cfg, TICK + 2, clock=lambda: TICK + 2)
            self.assertEqual((report["provider_calls"], report["facts_created"], report["reasons"]), (1, 2, {}))
            self.assertEqual(self.ws.query("SELECT body,status,origin FROM facts ORDER BY id"),
                             [(preference, "active", "openai_compatible"), (decision, "active", "openai_compatible")])
            result, = search(con, cfg, "先给结论", TICK + 2)["items"]
            self.assertEqual(result["summary"], preference)
            self.assertEqual(show(con, cfg, result["public_id"], TICK + 2)["body"], preference)
            self.assertEqual(self.ws.query("""
                SELECT e.role,e.message_id,f.occurred_at,e.occurred_at FROM facts f
                JOIN fact_evidence x ON f.id=x.fact_id JOIN source_events e ON e.id=x.event_id WHERE f.kind='preference'
                """), [("user", "thread-01:user", AT - 2, AT - 2)])

            local = self.ws.configure()
            self.run_compact(con, local, TICK + 3, selected=1, force=True)
            sql = "SELECT brief_json FROM briefs WHERE project_id=1"
            self.assertEqual(json.loads(self.ws.query(sql)[0][0])["preferences"], preference)
            cfg = self.external(server)
            external = self.run_compact(con, cfg, TICK + 4, selected=1, force=True)
            self.assertEqual((external["provider_calls"], external["fallback"]), (1, 0))
            self.assertEqual(json.loads(self.ws.query(sql)[0][0])["preferences"], "沟通时结论先行。")

    def test_root_failure_falls_back_to_local_stable_statement_extraction(self):
        """
        根结构错误才触发规则回退；本地仍识别临时限定，有效外部转述可独立入库。

        @return 无。
        """
        cfg, con = self.memory()
        source = self.source()
        fallback_pref, external_pref = "我长期使用 macOS。", "长期使用合成型号的主力手机。"
        external_source = "我偏好英文回复。仅本轮会话，明天还没决定。我的主力手机是合成型号。"
        cases = ("我偏好中文回复。仅今天有效，明天恢复默认。" + fallback_pref,
                 "我偏好短答案。仅当前会话，不要长期记住。", "我偏好 Markdown，仅本会话有效。",
                 "我偏好 Markdown（仅本会话有效）。", "我偏好用表格；仅今天有效。", external_source)
        for i, text in enumerate(cases):
            source.thread(f"scope-{i}", text=text)
        scan(con, cfg, TICK)
        scan(con, cfg, TICK + 1)
        with HTTPStub() as server:
            def respond(payload):
                """
                大多数任务返回错误结构，含独立手机自述的任务返回合法转述。

                @param payload 兼容 API 收到的完整请求。
                @return 对照组候选响应。
                """
                entry = next(e for e in request_body(payload)["evidence"] if e["role"] == "user")
                if entry["text"] != external_source:
                    return completion({"facts": {}})
                return completion({"facts": [{"kind": "preference", "text": external_pref, "evidence_ids": [entry["id"]]}]})

            server.respond = respond
            cfg = self.external(server)
            result = distill(con, cfg, TICK + 2, clock=lambda: TICK + 2)
            self.assertEqual((result["provider_calls"], result["facts_created"], result["reasons"]),
                             (6, 2, {"E_CANDIDATE_INVALID": 5}))
            self.assertEqual(result["filtered_reasons"], {"schema_invalid": 5})
        self.assertCountEqual(self.ws.query("SELECT kind,body,status,origin FROM facts"), [
            ("preference", fallback_pref, "active", "rule_only"),
            ("preference", external_pref, "active", "openai_compatible"),
        ])
        cfg = self.ws.configure()
        self.run_compact(con, cfg, TICK + 3, selected=1, force=True)
        body = json.loads(self.ws.query("SELECT brief_json FROM briefs WHERE project_id=1")[0][0])
        self.assertCountEqual(body["preferences"].splitlines(), (fallback_pref, external_pref))

    def test_v031_ac07_live_hidden_names_override_visible_names(self):
        """
        不重扫验证黑名单即时生效，同名、禁用、缺根和越界仍严格保护。

        @return 无。
        """
        local, con = self.memory()
        target, visible, ignored, disabled, outside, missing = [self.project(con, name) for name in
                                                               ("name-target", "visible-name", "ignored-name", "off", "outside-name", "missing-name")]
        for row, label in zip((visible, ignored, disabled, outside, missing), ("测试", "测试", "禁用名称", "越界名称", "缺根名称")):
            con.execute("UPDATE projects SET name=? WHERE id=?", (label, row["id"]))
        con.execute("UPDATE projects SET enabled=0 WHERE id=?", (disabled["id"],))
        con.execute("UPDATE projects SET root=NULL WHERE id=?", (missing["id"],))
        safe, common = "独立可发规则", "回归测试通过"
        restricted = ("禁止提及禁用名称", "禁止提及从未登记的密名", "禁止提及越界名称", "禁止提及缺根名称")
        self.add(con, local, target, safe, common, *restricted)
        with HTTPStub() as server:
            server.respond = valid_response
            for i, rules in enumerate(([], [f"id:{ignored['external_id']}", "name:从未登记的密名"])):
                cfg = self.ws.configure(source={"local_roots": [target["root"], visible["root"], ignored["root"]],
                                                "ignore_projects": ["id:global", *rules]},
                                        distill={"provider": "openai_compatible", "openai_compatible":
                                                 {"base_url": server.base, "model": "fixture-model"}})
                self.assertEqual(self.run_compact(con, cfg, TICK + i, selected=target["id"], force=True)["provider_calls"], 1)
                packet = request_body(server.requests[-1][3])
                sent = {r["text"] for r in packet["facts"]}
                self.assertEqual(sent, {safe, common, restricted[1]} if i == 0 else {safe})
                self.assertEqual(con.execute("SELECT enabled FROM projects WHERE id=?", (ignored["id"],)).fetchone()[0], 1)

    def test_v031_ac08_private_identity_and_url_root_block_profile_projection(self):
        """
        跨项目画像也经过全库来源 ID、匿名事实 ID 与 URL 路径的原始检查。

        @return 无。
        """
        local, con = self.memory()
        source = self.source()
        hidden_root = self.ws.project / "private-fixture"
        hidden_root.mkdir()
        source.add_project("private-projection-id", hidden_root, "不可外发工程")
        source.thread("private-fixture-thread", project="private-projection-id")
        scan(con, local, TICK)
        scan(con, local, TICK + 1)
        self.run_compact(con, local, TICK + 2, force=True)
        target = self.project(con, "profile-outbound")
        safe = "我长期使用合成笔记设备。"
        fact_id, = self.add(con, local, target, safe, kind=Kind.PREFERENCE)
        forbidden = ("private-projection-id", "private-fixture-thread:run", "private-fixture-thread:user", fact_id,
                     "https://example.invalid" + str(hidden_root) + "/reference")
        self.add(con, local, target, *(f"我长期使用 {value}。" for value in forbidden), kind=Kind.PREFERENCE)
        with HTTPStub() as server:
            server.respond = valid_response
            cfg = self.ws.configure(source={"ignore_projects": ["id:private-projection-id"]},
                                    distill={"provider": "openai_compatible", "openai_compatible":
                                             {"base_url": server.base, "model": "fixture-model"}})
            self.assertEqual(self.run_compact(con, cfg, TICK + 3, force=True)["provider_calls"], 2)
            for request in server.requests:
                packet = request_body(request[3])
                self.assertEqual([f["text"] for f in packet["facts"]], [safe])
                raw = json.dumps(packet, ensure_ascii=False)
                self.assertTrue(all(value not in raw for value in forbidden))

    def test_v031_ac13_profiles_revalidate_original_projects_and_settle_drift(self):
        """
        用真实来源复核合格画像，阻断敏感、来源变动和请求中的授权变化。

        @return 无。
        """
        local, con = self.memory()
        source = self.source()
        for i in range(3):
            root = self.ws.project / str(i)
            root.mkdir()
            source.add_project(f"profile-source-{i}", root, f"合成画像工程{i}")
        safe, sensitive, lost = ("我长期使用 profileSafeDevice。", "我长期使用 profileSensitiveDevice。", "我长期使用 profileLostDevice。")
        for i, text in enumerate((safe, sensitive + "\napi_key=fixtureonly0011223344556677", lost)):
            source.thread(f"profile-thread-{i}", project=f"profile-source-{i}", text=text)
        scan(con, local, TICK)
        scan(con, local, TICK + 1)
        self.assertEqual(distill(con, local, TICK + 2, clock=lambda: TICK + 2)["facts_created"], 3)
        source.update("profile-thread-2", at=AT + 1, text="我长期使用另一台设备。")
        with HTTPStub() as server:
            def drift(payload):
                """
                在服务收到请求后撤回画像所属项目授权，仍返回可确认用量。

                @param payload 当前 loopback 请求。
                @return 独立的合成模型结果。
                """
                self.ws.configure(source={"ignore_projects": ["id:profile-source-0"]})
                return valid_response(payload)

            server.respond = drift
            cfg = self.external(server)
            report = self.run_compact(con, cfg, TICK + 3, selected=1, force=True)
            self.assertEqual((report["provider_calls"], report["reasons"]), (1, {"snapshot_changed": 1}))
            raw = server.requests[0][3]["messages"][1]["content"]
            self.assertIn(safe, raw)
            for blocked in (sensitive, lost, "fixtureonly", "profile-thread-0"):
                self.assertNotIn(blocked, raw)
            self.assertEqual(self.ws.query("SELECT count(*) FROM briefs"), [(0,)])
            self.assertEqual(self.ws.query("SELECT count(*) FROM usage_ledger WHERE error_code='snapshot_changed'"), [(1,)])

    def test_v031_ac15_window_boundaries_filter_packet_without_filtering_search(self):
        """
        精确验证 21 天边界，从真实项目包、全局投影及底表分别观察。

        @return 无。
        """
        from easy_memory.search import search

        local, con = self.memory()
        p = self.project(con, "window-edge")
        at = TICK + 21 * DAY
        entries = ("边界可见甲", "边界可见乙", "边界已退出丙")
        for offset, text in zip((1, 0, -1), entries):
            self.add(con, local, p, text, at=TICK + offset, kind=Kind.NOTE)
        self.run_compact(con, local, at, force=True)
        self.assertNotIn(entries[2], self.ws.query("SELECT brief_json FROM briefs WHERE project_id=?", (p["id"],))[0][0])
        with HTTPStub() as server:
            def respond(payload):
                """
                项目候选包含独立边界标记，供全局正式正文复用。

                @param payload 实际发出的请求。
                @return 已知仅两条在窗口内的项目正文。
                """
                packet = request_body(payload)
                reply = candidate(packet)
                if packet["scope"] == "project":
                    reply["brief"] = {**PROJECT_BODY, "position": "\n".join(entries[:2])}
                return completion(reply)

            server.respond = respond
            cfg = self.external(server)
            self.assertEqual(self.run_compact(con, cfg, at, force=True)["provider_calls"], 2)
            for req in server.requests:
                data = req[3]["messages"][1]["content"]
                self.assertTrue(all(text in data for text in entries[:2]))
                self.assertNotIn(entries[2], data)
            self.assertEqual([r["summary"] for r in search(con, cfg, entries[2], at)["items"]], [entries[2]])
            self.assertEqual(self.ws.query("SELECT count(*) FROM facts_fts"), [(3,)])

    def test_v031_ac20_profile_and_complete_request_share_existing_budget_and_schedule(self):
        """
        多项目仍至多一次全局，预演不写；合格画像与最小投影无法同装时本地降级。

        @return 无。
        """
        local, con = self.memory()
        p, q = [self.project(con, f"budget-profile-{i}") for i in range(2)]
        portrait = "我长期使用" + "端" * 245 + "。"
        self.add(con, local, p, portrait, kind=Kind.PREFERENCE)
        self.add(con, local, p, *[f"必须核对独立规范 {j}。" for j in range(9)])
        self.add(con, local, q, *[f"必须遵守长期说明 {j}。" for j in range(10)])
        with HTTPStub() as server:
            server.respond = valid_response
            cfg = self.external(server)
            before = self.ws.snapshot()
            preview = self.run_compact(con, cfg, dry_run=True)
            self.assertEqual((preview["due"], preview["estimated_provider_calls"], preview["provider_calls"]), (3, 3, 0))
            self.assertEqual(self.ws.snapshot(), before)
            result = self.run_compact(con, cfg)
            self.assertEqual((result["provider_calls"], result["retired"]), (3, 0))
            packets = [request_body(req[3]) for req in server.requests]
            self.assertEqual([p["scope"] for p in packets], ["project", "project", "global"])
            self.assertEqual([p["max_retirements"] for p in packets], [2, 2, 0])
            self.assertEqual([f["text"] for f in packets[-1]["facts"]], [portrait])
            self.assertEqual(self.ws.query("SELECT reserved_in FROM usage_ledger ORDER BY id"),
                             [(int(req[2]["Content-Length"]),) for req in server.requests])
            cfg = self.external(server, max_input_tokens=2000)
            result = self.run_compact(con, cfg, TICK + 1, selected=1, force=True)
            self.assertEqual((result["provider_calls"], result["reasons"], len(server.requests)), (0, {"input_limit": 1}, 3))
            self.assertIn(portrait, self.ws.query("SELECT brief_json FROM briefs WHERE project_id=1")[0][0])

    def test_multi_project_preview_budget_and_real_order(self):
        """
        预演只读并累计额度；真实执行先两个项目、再一次全局，匿名范围完整。

        @return 无。
        """
        cfg, con = self.memory()
        alpha, beta = (self.project(con, label) for label in ("alpha", "beta"))
        for p in (alpha, beta):
            self.add(con, cfg, p, *(f"合格规范 {i}" for i in range(10)))
        with HTTPStub() as server:
            server.respond = valid_response
            cfg = self.external(server, budget={"daily_calls": 1})
            before = self.ws.snapshot()
            preview = self.run_compact(con, cfg, dry_run=True)
            self.assertEqual((preview["due"], preview["estimated_provider_calls"], preview["refreshed"],
                              preview["provider_calls"], preview["source_revalidated"], preview["would_retire"]), (3, 1, 0, 0, False, None))
            self.assertEqual(self.ws.snapshot(), before)
            self.assertEqual(server.requests, [])
            cfg = self.external(server, budget={"daily_calls": 0, "monthly_calls": 0},
                                external_projects=["historical-project"])
            result = self.run_compact(con, cfg)
            self.assertEqual((result["refreshed"], result["provider_calls"], result["fallback"]), (3, 3, 0))
            requests = [request_body(entry[3]) for entry in server.requests]
            self.assertEqual([r["scope"] for r in requests], ["project", "project", "global"])
            keys = {p["project_key"] for p in (alpha, beta)}
            self.assertEqual({r["project"] for r in requests[:2]}, keys)
            self.assertEqual({p["project"] for p in requests[-1]["projects"]}, keys)
            self.assertEqual(requests[-1]["max_retirements"], 0)
            for request in requests:
                self.assertIsNone(request["previous_brief"])
                encoded = json.dumps(request, ensure_ascii=False)
                self.assertNotIn("合成工程", encoded)
                self.assertNotIn(str(self.ws.project), encoded)
                self.assertNotIn("historical-project", encoded)
                for field in request["facts"]:
                    self.assertEqual(set(field), {"id", "kind", "text", "occurred_at", "manual"})
            measured = [(int(headers["Content-Length"]),) for _, _, headers, _ in server.requests]
            self.assertEqual(self.ws.query("SELECT reserved_in FROM usage_ledger ORDER BY id"), measured)
            global_only = self.run_compact(con, cfg, TICK + 1, selected=1, force=True)
            self.assertEqual((global_only["selected"], global_only["retired"], len(server.requests)), (1, 0, 4))
            self.assertEqual(request_body(server.requests[-1][3])["scope"], "global")

    def test_sensitive_associations_and_changed_raw_thread_never_leave_home(self):
        """
        一条交叉证据或实际来源变化阻断该事实，不影响另一干净输入。

        @return 无。
        """
        local, con = self.memory()
        source = self.source()
        private = "敏感来源仅本机保留"
        blocked = "多条证据不能绕过限制"
        normal = "孤立的人工规范"
        p = self.record_source(con, local, source, [f"发布必须核对{blocked}。"])
        source.thread("with-secret", text=f"发布必须核对{private}。\napi_key=fixtureonly0011223344556677")
        scan(con, local, TICK + 1)
        scan(con, local, TICK + 2)
        self.assertEqual(distill(con, local, TICK + 3, clock=lambda: TICK + 3)["facts_created"], 1)
        con.execute("""
            INSERT INTO fact_evidence SELECT f.id,e.id FROM facts f,source_events e JOIN sessions s ON s.id=e.session_id
            WHERE f.body LIKE ? AND s.thread_id='with-secret' AND e.role='user'
            """, (f"%{blocked}%",))
        self.add(con, local, p, normal)
        source.thread("source-will-change", at=AT + 100, text="发布必须核对随时可改的事实。")
        scan(con, local, TICK + 4)
        scan(con, local, TICK + 5)
        self.assertEqual(distill(con, local, TICK + 6, clock=lambda: TICK + 6)["facts_created"], 1)
        with HTTPStub() as server:
            server.respond = valid_response
            cfg = self.external(server)
            source.update("source-will-change", at=AT + 200, text="发布必须核对已变化的正文。")
            before = self.ws.snapshot()
            preview = self.run_compact(con, cfg, TICK + 10, dry_run=True, force=True)
            self.assertEqual((preview["estimated_provider_calls"], preview["source_revalidated"]), (2, False))
            self.assertEqual(self.ws.snapshot(), before)
            self.assertEqual(server.requests, [])
            result = self.run_compact(con, cfg, TICK + 10, force=True)
            self.assertEqual((result["provider_calls"], result["retired"]), (2, 0))
            for _, _, _, payload in server.requests:
                text = payload["messages"][1]["content"]
                self.assertIn(normal, text)
                for marker in (private, blocked, "随时可改", "已变化", "with-secret", "synthetic-thread", "fixtureonly"):
                    self.assertNotIn(marker, text)
            self.assertTrue(all(row["limited"] for row in result["items"]))
            self.assertEqual(self.ws.query("SELECT count(*) FROM facts WHERE status='active'"), [(4,)])

    def test_global_packet_excludes_hidden_and_outside_root_and_empty_force_clears(self):
        """
        旧全局正文不能带回黑名单或本地专用项目；输入清空后强制也不发请求。

        @return 无。
        """
        local, con = self.memory()
        visible, hidden, outside = (self.project(con, key) for key in ("visible", "hidden", "outside"))
        self.add(con, local, visible, "合格的简报标记", expiry=TICK + 2)
        self.add(con, local, hidden, "隐藏的简报标记")
        self.add(con, local, outside, "本地专用简报标记")
        self.run_compact(con, local, force=True)
        render_all(con, local, TICK)
        paths = list((self.ws.home / "views").glob("**/BRIEF.md"))
        self.assertEqual(len(paths), 4)

        with HTTPStub() as server:
            server.respond = valid_response
            cfg = self.ws.configure(source={"ignore_projects": ["id:src-hidden"], "local_roots": [visible["root"]]},
                                    distill={"provider": "openai_compatible", "openai_compatible": {
                                        "base_url": server.base, "model": "fixture-model"}})
            refreshed = self.run_compact(con, cfg, TICK + 1, selected=1, force=True)
            self.assertEqual((refreshed["provider_calls"], refreshed["retired"]), (1, 0))
            packet = request_body(server.requests[0][3])
            self.assertEqual([row["project"] for row in packet["projects"]], [visible["project_key"]])
            self.assertIsNone(packet["previous_brief"])
            raw = json.dumps(packet, ensure_ascii=False)
            self.assertIn("合格的简报标记", raw)
            self.assertNotIn("隐藏的简报标记", raw)
            self.assertNotIn("本地专用简报标记", raw)

            con.execute("UPDATE projects SET enabled=0 WHERE id=?", (outside["id"],))
            empty = self.run_compact(con, cfg, TICK + 2, force=True)
            self.assertEqual((empty["due"], empty["provider_calls"], empty["refreshed"]), (0, 0, 0))
            self.assertEqual(len(server.requests), 1)
            self.assertEqual(self.ws.query("SELECT brief_json,pending_global FROM briefs WHERE project_id=1"), [(None, 0)])
            render_all(con, cfg, TICK + 2)
            self.assertFalse(any(path.exists() for path in paths))

    def test_full_20000_byte_project_brief_passes_through_both_cli_selectors(self):
        """
        以真实 loopback 结果存满 20 KB 四栏，CLI 两种选择方式不再缩短任何正文。

        @return 无。
        """
        w = self.ws
        cfg, con = self.memory()
        project = self.project(con, "full-body")
        self.add(con, cfg, project, "合成简报依据。", at=now_ms() - 20)
        size = lambda value: len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode())
        sections = {"position": "", "architecture": '结构 "配置" \\ 舱。\n保持四栏。',
                    "deliverables": "合成产物𠀀。", "open_items": "仍需复核。"}
        remaining = 20000 - size(sections)
        sections["position"] = "核" * (remaining // 3) + "x" * (remaining % 3)
        self.assertEqual(size(sections), 20000)

        def reply(payload):
            """
            返回精确满额项目正文；关联全局使用正常主线候选。

            @param payload 待解析的本机 HTTP 请求。
            @return 合成的供应商响应及用量。
            """
            packet = request_body(payload)
            result = candidate(packet)
            if packet["scope"] == "project":
                result["brief"] = sections
            return completion(result)

        key = project["project_key"]
        with HTTPStub() as server:
            server.respond = reply
            self.external(server)
            report, raw = w.call("compact", "--project", key, "--force")
            self.assertEqual((report["provider_calls"], report["fallback"], report["filtered_reasons"]), (2, 0, {}))
            self.assertLessEqual(len(raw), 16000)
            (stored, mode), = w.query("SELECT brief_json,mode FROM briefs WHERE project_id=?", (project["id"],))
            self.assertEqual((len(stored.encode()), json.loads(stored), mode), (20000, sections, "external"))
            for args in (("--project", key), ("--cwd", project["root"])):
                found, raw = w.call("brief", *args)
                self.assertEqual(found["brief"], sections)
                self.assertTrue(raw.endswith(b"\n"))
                self.assertLessEqual(len(raw), 40000)

            sections["position"] += "x"
            report = w.call("compact", "--project", key, "--force")[0]
            self.assertEqual((report["fallback"], report["filtered_reasons"], report["degraded"]), (0, {"truncated": 1}, False))
            self.assertEqual(w.query("SELECT limited FROM briefs WHERE project_id=?", (project["id"],)), [(1,)])
            self.assertEqual(w.query("SELECT error_code FROM usage_ledger WHERE compact_project_id=? ORDER BY id", (project["id"],)),
                             [(None,), ("FILTERED:truncated=1",)])

    def test_project_byte_limit_and_global_all_or_local(self):
        """
        项目只发送完整可装包的事实，全局先缩减每个项目再拒绝漏项目外发。

        @return 无。
        """
        local, con = self.memory()
        p = self.project(con, "large")
        bodies = [f"合格规则 {i} " + "检查数据。" * 42 for i in range(8)]
        self.add(con, local, p, *bodies)
        with HTTPStub() as server:
            server.respond = valid_response
            cfg = self.external(server, max_input_tokens=3800, max_evidence=1, max_candidates=1)
            result = self.run_compact(con, cfg, selected=p["id"], force=True)
            sent = request_body(server.requests[0][3])
            self.assertEqual(sent["scope"], "project")
            self.assertGreater(len(sent["facts"]), 1)
            self.assertLess(len(sent["facts"]), len(bodies))
            self.assertEqual([f["text"] for f in sent["facts"]], list(reversed(bodies))[:len(sent["facts"])])
            self.assertTrue(result["items"][0]["limited"])
            self.assertLessEqual(int(server.requests[0][2]["Content-Length"]), 3800)

            small_projects = [self.project(con, f"compact-{i}") for i in range(5)]
            for project in small_projects:
                self.add(con, cfg, project, "完整短信息甲", "剩余内容" * 11)
            expected = {x["project_key"] for x in [p, *small_projects]}
            cfg = self.external(server, max_input_tokens=3720)
            global_report = self.run_compact(con, cfg, TICK + 1, selected=1, force=True)
            self.assertEqual((global_report["provider_calls"], global_report["retired"]), (1, 0))
            sent = request_body(server.requests[-1][3])
            self.assertEqual({x["project"] for x in sent["projects"]}, expected)
            self.assertTrue(global_report["items"][0]["limited"])
            self.assertLessEqual(int(server.requests[-1][2]["Content-Length"]), 3720)
            for entry in sent["projects"]:
                if entry["project"] != p["project_key"]:
                    self.assertNotIn("剩余内容" * 11, entry["brief"]["architecture"])
            count = len(server.requests)
            cfg = self.external(server, max_input_tokens=1400)
            before = self.ws.query("SELECT * FROM briefs WHERE project_id=1")
            blocked = self.run_compact(con, cfg, TICK + 2, selected=1, force=True)
            self.assertEqual((blocked["provider_calls"], blocked["reasons"], blocked["fallback"]), (0, {"input_limit": 1}, 0))
            self.assertEqual(blocked["items"][0]["action"], "skip")
            self.assertEqual(self.ws.query("SELECT * FROM briefs WHERE project_id=1"), before)
            self.assertEqual(len(server.requests), count)
            brief, = self.ws.query("SELECT brief_json FROM briefs WHERE project_id=1")
            self.assertEqual({x["project"] for x in json.loads(brief[0])["workstreams"]}, expected)

    def test_retired_source_in_new_project_body_is_not_reused_in_global_packet(self):
        """
        合法淘汰后可显示原候选，但全局只外发当前事实，不复用仍含已淘汰原文的正文。

        @return 无。
        """
        from easy_memory.briefs import collect_inputs

        cfg, con = self.memory()
        source = self.source()
        old = "发布必须核对旧审批规则。"
        target = "发布必须核对新版审批规则。"
        source.thread("independent-old", at=AT - 5, text=old)
        source.thread("independent-kept", text="发布必须核对独立验收记录。")
        scan(con, cfg, TICK - 3)
        scan(con, cfg, TICK - 2)
        self.assertEqual(distill(con, cfg, TICK - 1, clock=lambda: TICK - 1)["facts_created"], 2)
        project = con.execute("SELECT * FROM projects WHERE external_id='fixture-project'").fetchone()
        pid = project["id"]
        self.add(con, cfg, project, target, "保留当前的合成记录。")
        before = collect_inputs(con, cfg, TICK)[pid].source_hash

        with HTTPStub() as server:
            def respond(payload):
                """
                仅对项目返回合法替代关系和仍引用旧事实的正式候选。

                @param payload 本次 loopback 的完整请求。
                @return 实际送入校验器的响应字节。
                """
                packet = request_body(payload)
                if packet["scope"] == "global":
                    return completion(candidate(packet))
                aliases = {f["text"]: f["id"] for f in packet["facts"]}
                result = candidate(packet, [{"old_id": aliases[old], "replaced_by": aliases[target]}])
                result["brief"] = {**PROJECT_BODY, "architecture": old}
                return completion(result)

            server.respond = respond
            cfg = self.external(server)
            report = self.run_compact(con, cfg, selected=pid, force=True)
            self.assertEqual((report["refreshed"], report["provider_calls"], report["retired"]), (2, 2, 1))
            item = collect_inputs(con, cfg, TICK)[pid]
            self.assertEqual(item.body["architecture"], old)
            self.assertEqual(item.stored["source_hash"], before)
            self.assertFalse(item.matches_input)
            self.assertEqual(self.ws.query("SELECT f.body FROM brief_baseline b JOIN facts f ON f.id=b.fact_id WHERE b.project_id=? AND f.status<>'active'",
                                           (pid,)), [])
            self.assertEqual(self.ws.query("SELECT count(*) FROM brief_baseline WHERE project_id=?", (pid,)), [(3,)])
            packet = request_body(server.requests[-1][3])
            self.assertEqual(packet["scope"], "global")
            self.assertNotIn(old, server.requests[-1][3]["messages"][1]["content"])
            self.assertIn(target, packet["projects"][0]["brief"]["architecture"])

    def test_automatic_retirements_are_atomic_and_independent_of_manual_chain(self):
        """
        两条旧规则可归到一个人工目标，保留历史和独立索引治理。

        @return 无。
        """
        cfg, con = self.memory()
        source = self.source()
        texts = [f"发布必须核对字段 fixture_{i}。" for i in range(7)]
        p = self.record_source(con, cfg, source, texts)
        target_text = "发布必须核对新的完整规则。"
        target, = self.add(con, cfg, p, target_text)
        olds = self.ws.query("SELECT id,public_id,valid_from FROM facts WHERE body IN (?,?) ORDER BY id", texts[:2])

        def retire(payload):
            """
            按实际发送的正文找到标识并构造两条同目标关系。

            @param payload 真实的 loopback 请求。
            @return 有效项目或全局响应。
            """
            packet = request_body(payload)
            aliases = {f["text"]: f["id"] for f in packet["facts"]}
            relations = [] if packet["scope"] == "global" else [
                {"old_id": aliases[text], "replaced_by": aliases[target_text], "reason": "检查流程已替换"} for text in texts[:2]]
            return completion(candidate(packet, relations))

        with HTTPStub() as server:
            server.respond = retire
            cfg = self.external(server)
            statements = (
                "SELECT id,status,valid_to,retired_at FROM facts ORDER BY id",
                "SELECT rowid FROM facts_fts ORDER BY rowid",
                "SELECT rowid FROM facts_cjk_fts ORDER BY rowid",
                "SELECT fact_id,entity FROM fact_entities ORDER BY fact_id,entity",
                "SELECT * FROM fact_retirements", "SELECT * FROM brief_baseline", "SELECT * FROM briefs",
                "SELECT * FROM view_state",
            )
            before = [self.ws.query(sql) for sql in statements]
            con.execute("CREATE TRIGGER fail_retirement BEFORE INSERT ON briefs WHEN NEW.project_id<>1 "
                        "BEGIN SELECT RAISE(ABORT,'fixture'); END")
            with self.assertRaises(EmemError) as failed:
                self.run_compact(con, cfg, selected=p["id"], force=True)
            self.assertEqual(failed.exception.code, "E_STORAGE")
            self.assertEqual([self.ws.query(sql) for sql in statements], before)
            self.assertEqual(self.ws.query("SELECT state,used_in,used_out,error_code FROM usage_ledger"),
                             [("settled", 42, 7, "E_STORAGE")])
            self.assertEqual(len(server.requests), 1)
            con.execute("DROP TRIGGER fail_retirement")

            result = self.run_compact(con, cfg, selected=p["id"], force=True)
            self.assertEqual((result["provider_calls"], result["retired"], result["refreshed"]), (2, 2, 2))
        target_i, = self.ws.query("SELECT id FROM facts WHERE public_id=?", (target,))
        self.assertEqual(self.ws.query("SELECT old_id,replaced_by FROM fact_retirements ORDER BY old_id"),
                         [(old[0], target_i[0]) for old in olds])
        for ident, public, valid_from in olds:
            self.assertEqual(self.ws.query("SELECT status,valid_to,retired_at,supersedes_id FROM facts WHERE id=?", (ident,)),
                             [("superseded", max(valid_from, TICK), TICK, None)])
            for table, field in (("facts_fts", "rowid"), ("facts_cjk_fts", "rowid"), ("fact_entities", "fact_id")):
                self.assertEqual(self.ws.query(f"SELECT count(*) FROM {table} WHERE {field}=?", (ident,)), [(0,)])
            detail = self.ws.call("show", public)[0]
            self.assertEqual((detail["version_chain"], detail["replaced_by"], detail["status"]), ([public], target, "superseded"))
            self.assertTrue(detail["evidence"])
        self.assertEqual(self.ws.call("search", "fixture_0")[0]["items"], [])
        self.assertEqual(self.ws.call("projects")[0]["items"][0]["active_facts"], 6)
        self.assertEqual(len(self.ws.call("recent", "--project", p["project_key"])[0]["items"]), 6)
        self.assertEqual(self.ws.call("brief", "--project", p["project_key"])[0]["brief"], PROJECT_BODY)
        forgotten = self.ws.call("forget", olds[0][1])[0]
        self.assertEqual(forgotten["forgotten_versions"], 1)
        self.assertEqual(self.ws.call("show", target)[0]["status"], "active")
        self.assertEqual(self.ws.query("SELECT old_id,replaced_by FROM fact_retirements"), [(olds[1][0], target_i[0])])

    def test_usage_accounting_survives_stale_and_rolled_back_results(self):
        """
        模型等待时没有事务；过期、配置漂移和写库失败均保留实际账单。

        @return 无。
        """
        local, con = self.memory()
        p = self.project(con, "races")
        tick = [TICK]
        self.add(con, local, p, "即将过期规范", expiry=TICK + 1)
        generate = OpenAICompatibleDistiller.generate
        with HTTPStub() as server:
            server.respond = valid_response
            cfg = self.external(server)

            def complete(provider, packet, limits):
                """
                在真实 HTTP 边界观察事务、时间及配置变化。

                @param provider 使用隔离端点的适配器。
                @param packet 当前匿名输入。
                @param limits 实际请求边界。
                @return 合成供应商的真实适配结果。
                """
                self.assertFalse(con.in_transaction)
                response = generate(provider, packet, limits)
                tick[0] += 1
                return response

            with patch.object(OpenAICompatibleDistiller, "generate", complete):
                changed = compact(con, cfg, TICK, selected=p["id"], force=True, clock=lambda: tick[0])
            self.assertEqual((changed["reasons"], changed["refreshed"], changed["provider_calls"]), ({"snapshot_changed": 1}, 0, 1))
            self.assertEqual(self.ws.query("SELECT count(*) FROM brief_baseline"), [(0,)])
            self.add(con, cfg, p, "不会过期的规范", at=TICK + 2)
            tick[0] = TICK + 2

            def revoke(provider, packet, limits):
                """
                模拟等待响应时用户收紧本机项目范围。

                @param provider 使用隔离端点的适配器。
                @param packet 即将交给供应商的输入。
                @param limits 正常请求上限。
                @return 已计量的真实适配结果。
                """
                response = complete(provider, packet, limits)
                self.ws.configure(source={"ignore_projects": ["id:src-races"]})
                return response

            with patch.object(OpenAICompatibleDistiller, "generate", revoke):
                denied = compact(con, cfg, TICK + 2, selected=p["id"], force=True, clock=lambda: tick[0])
            self.assertEqual((denied["reasons"], denied["refreshed"], denied["retired"], denied["provider_calls"]),
                             ({"snapshot_changed": 2}, 0, 0, 1))
            cfg = self.external(server)
            con.execute("CREATE TRIGGER fail_store BEFORE INSERT ON briefs WHEN NEW.project_id<>1 BEGIN SELECT RAISE(ABORT,'fixture'); END")
            with self.assertRaises(EmemError) as failed:
                self.run_compact(con, cfg, TICK + 4, selected=p["id"], force=True)
            self.assertEqual((failed.exception.code, failed.exception.details["compact"]["provider_calls"]), ("E_STORAGE", 1))
            self.assertEqual(self.ws.query("SELECT count(*) FROM briefs"), [(0,)])
            self.assertEqual(self.ws.query("SELECT count(*) FROM fact_retirements"), [(0,)])
            self.assertEqual(self.ws.query("SELECT state,used_in,used_out,error_code FROM usage_ledger ORDER BY id"),
                             [("settled", 42, 7, "snapshot_changed")] * 2 + [("settled", 42, 7, "E_STORAGE")])

    def test_recover_reserved_avoids_replay_even_with_force(self):
        """
        实际发送后模拟进程中断，恢复仅改账本状态，不重发同一输入。

        @return 无。
        """
        local, con = self.memory()
        p = self.project(con, "replay")
        self.add(con, local, p, "等待结算的规则")
        generate = OpenAICompatibleDistiller.generate
        with HTTPStub() as server:
            server.respond = valid_response
            cfg = self.external(server)

            def interrupt(provider, packet, limits):
                """
                在实际 loopback 返回后退出，不进入业务结算。

                @param provider 仅连接本次 loopback 的供应商。
                @param packet 本次外发的原子事实。
                @param limits 请求边界。
                @return 无，此处总是模拟中断。
                @throws KeyboardInterrupt 中断已预占的请求。
                """
                generate(provider, packet, limits)
                raise KeyboardInterrupt

            with patch.object(OpenAICompatibleDistiller, "generate", interrupt), self.assertRaises(KeyboardInterrupt):
                self.run_compact(con, cfg, selected=p["id"], force=True)
            self.assertEqual(self.ws.query("SELECT state FROM usage_ledger"), [("reserved",)])
            real = self.run_compact(con, cfg, TICK + 1, selected=p["id"], force=True)
            self.assertEqual(real["items"][0]["reason"], "interrupted_request")
            self.assertEqual(self.ws.query("SELECT state,error_code FROM usage_ledger WHERE compact_project_id=?", (p["id"],)),
                             [("unknown", "E_PROVIDER_INTERRUPTED")])
            self.assertEqual([request_body(r[3])["scope"] for r in server.requests], ["project", "global"])
            retry = self.run_compact(con, cfg, TICK + 2, selected=p["id"], force=True)
            self.assertEqual(retry["items"][0]["provider_calls"], 0)
            options = {"provider": "openai_compatible", "openai_compatible": {
                "base_url": server.base, "model": "fixture-model", "compact_model": "C"}}
            previous = len(server.requests)
            cfg = self.ws.configure(distill=options, budget={"daily_calls": previous})
            blocked = self.run_compact(con, cfg, TICK + 3, selected=p["id"], force=True)
            self.assertEqual((blocked["provider_calls"], blocked["items"][0]["reason"]), (0, "budget_exhausted"))
            self.assertEqual(len(server.requests), previous)
            cfg = self.ws.configure(distill=options)
            switched = self.ws.call("compact", "--force", "--project", p["project_key"])[0]
            self.assertEqual((switched["items"][0]["action"], switched["items"][0]["provider_calls"]), ("external", 1))
            first, latest = self.ws.query("SELECT model,compact_key,state FROM usage_ledger WHERE compact_project_id=? ORDER BY id",
                                          (p["id"],))
            self.assertEqual((first[0], first[2], latest[0], latest[2]), ("fixture-model", "unknown", "C", "settled"))
            self.assertEqual(first[1], latest[1])

    def test_preexisting_primary_circuit_chooses_compact_fallback_without_extending_cutoff(self):
        """
        历史蒸馏故障使归并首选熔断，预演无写入，真实只占备选且沿用旧截止时间。

        @return 无。
        """
        from easy_memory.diagnostics import record_heartbeat, status

        local, con = self.memory()
        overall = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        self.add(con, local, overall, "跨项目发布须复核隔离测试结果。")
        w = self.ws
        with HTTPStub() as server:
            server.respond = valid_response
            cfg = w.configure(distill={"provider": "openai_compatible", "openai_compatible": {
                "base_url": server.base, "distill_model": "independent", "compact_model": "A", "compact_fallback_model": "BBBB"}})
            manager = BudgetManager(con, cfg)
            ended = TICK + 3
            with transaction(con):
                for i in range(3):
                    entry, why = manager.reserve(job(con, i), TICK + i, 10, 15, model="A")
                    self.assertIsNone(why)
                    manager.settle_entry(entry, TICK + i + 1, None, "E_PROVIDER_HTTP")
            at = ended + 900_000
            cutoff = ended + 3_600_000
            record_heartbeat(cfg, sync_at=at)
            self.assertTrue(manager.circuit_state(at, model="A")["open"])
            before = w.snapshot()
            preview = self.run_compact(con, cfg, at, selected=1, force=True, dry_run=True)
            self.assertEqual((preview["estimated_provider_calls"], preview["items"][0]["planned_action"]), (1, "external"))
            self.assertEqual(w.snapshot(), before)
            self.assertEqual(server.requests, [])
            actual = self.run_compact(con, cfg, at, selected=1, force=True)
            self.assertEqual((actual["provider_calls"], actual["fallback"], actual["degraded"], actual["reasons"]), (1, 0, False, {}))
            self.assertEqual([r[3]["model"] for r in server.requests], ["BBBB"])
            self.assertEqual(w.query("SELECT model,reserved_in FROM usage_ledger WHERE compact_project_id=1"),
                             [("BBBB", preview["items"][0]["estimated_input_units"])])
            self.assertEqual(w.query("SELECT stage,error_code,failed_at,retry_after FROM model_fallbacks"),
                             [("compact", "circuit_open", ended, cutoff)])
            state = status(con, cfg, at)
            self.assertEqual((state["health_warning"]["code"], state["circuit"]["open"]), ("model_fallback", False))
            self.assertIn("已切换至备选 BBBB", state["health_warning"]["message"])
            self.run_compact(con, cfg, cutoff - 1, selected=1, force=True)
            self.run_compact(con, cfg, cutoff, selected=1, force=True)
            self.assertEqual([r[3]["model"] for r in server.requests], ["BBBB", "BBBB", "A"])
            self.assertEqual(w.query("SELECT * FROM model_fallbacks"), [])

    def test_compact_fallback_failure_and_storage_rollback_keep_independent_bills(self):
        """
        备选失败只产生一次本地回退；备选成功却无法写入时，两笔账目仍真实保留。

        @return 无。
        """
        from easy_memory.diagnostics import record_heartbeat, status

        local, con = self.memory()
        overall = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        self.add(con, local, overall, "跨项目规则需要安全复核。")
        w = self.ws
        with HTTPStub() as server:
            options = {"base_url": server.base, "distill_model": "distill-fixture", "compact_model": "A", "compact_fallback_model": "B"}
            cfg = w.configure(distill={"provider": "openai_compatible", "openai_compatible": options})
            server.status, server.body = 503, b"{}"
            failed = self.run_compact(con, cfg, selected=1, force=True)
            self.assertEqual((failed["provider_calls"], failed["fallback"], failed["reasons"], failed["degraded"]),
                             (2, 1, {"E_PROVIDER_HTTP": 1}, True))
            record_heartbeat(cfg, sync_at=TICK)
            warning = status(con, cfg, TICK)["health_warning"]
            self.assertIn("回退本地", warning["message"])
            self.assertNotIn("已切换", warning["message"])
            cfg = w.configure(distill={"provider": "openai_compatible", "openai_compatible": options},
                              budget={"failure_threshold": 1})
            blocked = self.run_compact(con, cfg, TICK + 1, selected=1, force=True)
            self.assertEqual((blocked["provider_calls"], blocked["reasons"]), (0, {"circuit_open": 1}))

            cfg = w.configure(distill={"provider": "openai_compatible", "openai_compatible": {
                **options, "compact_model": "C", "compact_fallback_model": "D"}})

            def respond(payload):
                """
                首选在 HTTP 层失败，备选返回具有真实用量的成功文档。

                @param payload loopback 服务收到的实际请求。
                @return 合约响应或故障正文。
                """
                server.status = 503 if payload["model"] == "C" else 200
                return b"{}" if server.status == 503 else valid_response(payload)

            server.respond = respond
            before = w.query("SELECT * FROM briefs")
            con.execute("CREATE TRIGGER fail_backup_store BEFORE INSERT ON briefs BEGIN SELECT RAISE(ABORT,'fixture'); END")
            with self.assertRaises(EmemError) as error:
                self.run_compact(con, cfg, TICK + 2, selected=1, force=True)
            self.assertEqual((error.exception.code, error.exception.details["compact"]["provider_calls"]), ("E_STORAGE", 2))
            self.assertEqual(w.query("SELECT * FROM briefs"), before)
            rows = w.query("SELECT model,state,used_in,used_out,error_code,compact_key FROM usage_ledger ORDER BY id")
            self.assertEqual([row[:5] for row in rows], [
                ("A", "unknown", None, None, "E_PROVIDER_HTTP"), ("B", "unknown", None, None, "E_PROVIDER_HTTP"),
                ("C", "unknown", None, None, "E_PROVIDER_HTTP"), ("D", "settled", 42, 7, "E_STORAGE")])
            self.assertEqual(len({row[-1] for row in rows}), 1)

    def test_failed_compact_primary_never_sends_fallback_after_authorization_changes(self):
        """
        首选故障回包前收回外发授权；真实使用仍入账，不向备选发请求，不写过期正文。

        @return 无。
        """
        local, con = self.memory()
        scope = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        self.add(con, local, scope, "必须先检查外发授权。")
        w = self.ws
        with HTTPStub() as server:
            cfg = w.configure(distill={"provider": "openai_compatible", "openai_compatible": {
                "base_url": server.base, "compact_model": "A", "compact_fallback_model": "B"}})

            def revoke(payload):
                """
                只修改当前测试目录的合成授权配置，并返回供应商故障。

                @param payload 伪服务收到的请求；测试另行核对实际目标。
                @return 合成故障正文。
                """
                w.configure(distill={"provider": "rule_only"})
                return b"{}"

            server.status, server.respond = 503, revoke
            result = self.run_compact(con, cfg, selected=1, force=True)
            self.assertEqual((result["provider_calls"], result["refreshed"], result["reasons"]), (1, 0, {"snapshot_changed": 1}))
            self.assertEqual([entry[3]["model"] for entry in server.requests], ["A"])
            self.assertEqual(w.query("SELECT model,state,error_code FROM usage_ledger"), [("A", "unknown", "E_PROVIDER_HTTP")])
            self.assertEqual(w.query("SELECT * FROM briefs"), [])
            self.assertEqual(w.call("status")[0]["model_fallbacks"], [])

    def test_stage_one_budget_and_mixed_provider_failures_are_shared(self):
        """
        部分同账本用量来自 Stage 1；两阶段失败共同开路，候选错误打断计数。

        @return 无。
        """
        local, con = self.memory()
        p = self.project(con, "meter")
        self.add(con, local, p, "合格的调用预算测试事实")
        with HTTPStub() as server:
            cfg = self.external(server, budget={"daily_calls": 1})
            manager = BudgetManager(con, cfg)
            first = job(con, 1)
            with transaction(con):
                entry, reason = manager.reserve(first, TICK, 10, 15, model="fixture-model")
                self.assertIsNone(reason)
                manager.settle_entry(entry, TICK, None, "E_PROVIDER_HTTP")
            denied = self.run_compact(con, cfg, selected=p["id"], force=True)
            self.assertEqual((denied["provider_calls"], denied["reasons"]), (0, {"budget_exhausted": 2}))
            cfg = self.external(server, budget={"daily_calls": 0, "monthly_calls": 0})
            manager = BudgetManager(con, cfg)
            server.body = completion("{invalid")
            invalid = self.run_compact(con, cfg, TICK + 1, selected=p["id"], force=True)
            self.assertEqual(invalid["reasons"], {"E_CANDIDATE_INVALID": 1})
            self.assertEqual(self.run_compact(con, cfg, TICK + 1, selected=1, force=True)["reasons"], {"E_CANDIDATE_INVALID": 1})
            self.assertFalse(invalid["degraded"])
            self.assertEqual(manager.circuit_state(TICK + 1, model="fixture-model")["failures"], 0)
            second = job(con, 2)
            with transaction(con):
                entry, reason = manager.reserve(second, TICK + 2, 10, 15, model="fixture-model")
                self.assertIsNone(reason)
                manager.settle_entry(entry, TICK + 2, None, "E_PROVIDER_RATE_LIMIT")
            server.status, server.body = 503, b""
            broken = self.run_compact(con, cfg, TICK + 3, selected=p["id"], force=True)
            self.assertEqual(broken["reasons"], {"E_PROVIDER_HTTP": 1})
            self.assertEqual(self.run_compact(con, cfg, TICK + 3, selected=1, force=True)["reasons"], {"E_PROVIDER_HTTP": 1})
            circuit = manager.circuit_state(TICK + 4, model="fixture-model")
            self.assertEqual((circuit["open"], circuit["failures"], circuit["until"]), (True, 3, "2026-01-01T01:21:40.013+00:00"))
            self.assertTrue(manager.circuit_state(TICK + 3 + 3_600_000 - 1, model="fixture-model")["open"])
            self.assertFalse(manager.circuit_state(TICK + 3 + 3_600_000, model="fixture-model")["open"])
            self.add(con, cfg, p, "新输入也要等冷却", at=TICK + 5)
            blocked = self.run_compact(con, cfg, TICK + 5, selected=p["id"], force=True)
            self.assertEqual((blocked["provider_calls"], blocked["reasons"]), (0, {"circuit_open": 1}))
            blocked_global = self.run_compact(con, cfg, TICK + 5, selected=1, force=True)
            self.assertEqual((blocked_global["provider_calls"], blocked_global["reasons"]), (0, {"circuit_open": 1}))

            con.execute("UPDATE distill_jobs SET state='fallback',finished_at=? WHERE id IN (?,?)", (TICK + 2, first, second))
            self.source().thread("blocked-stage-one", text="发布必须核对熔断期间的本地规则。")
            scan(con, cfg, TICK + 5)
            scan(con, cfg, TICK + 6)
            stage_one = distill(con, cfg, TICK + 7, clock=lambda: TICK + 7)
            self.assertEqual((stage_one["provider_calls"], stage_one["facts_created"], stage_one["reasons"]),
                             (0, 1, {"circuit_open": 1}))
            self.assertEqual(len(server.requests), 4)


class CompactProtocolTest(IsolatedTest):

    """
    直接调用真实协议校验器，独立覆盖逐条过滤、整份失败和精确容量。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def packet(self, size):
        """
        构造固定时序事实，包括人工替代目标和一条不同类型。

        @param size 实际发送的完整事实数。
        @return 与固定候选对应的合成项目包。
        """
        return CompactPacket("p_fixture", tuple(CompactFact(i, f"a{i}", 42, Kind.NOTE if i == 7 else Kind.RULE,
                             "manual" if i == 8 else "rule_only", "需核对 src/core.py", str(i), AT + i, AT)
                             for i in range(1, size + 1)))

    def test_exact_global_capacity_and_temperature_independent_clipping(self):
        """
        实发画像和主线支撑精确边界；三种容量裁剪同一次结果只计一笔。

        @return 无。
        """
        size = lambda value: len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode())
        projects = tuple(CompactProject(f"p_{i}", (), AT - i) for i in range(8))
        packet = CompactPacket("global", self.packet(1).facts, projects)
        profile = "偏" * 1064 + '\U00020000"'
        summary = "甲" * 397 + '\U00020000"x"yz'
        self.assertEqual((size(profile), len(summary.encode())), (3200, 1200))
        work = [{"project": p.key, "summary": summary} for p in projects[:5]]
        work.append({"project": projects[5].key, "summary": ""})
        body = {"preferences": profile, "workstreams": work}
        remainder = 10000 - size(body)
        work[-1]["summary"] = "末" * (remainder // 3) + "x" * (remainder % 3)
        self.assertEqual(size(body), 10000)
        counts = Counter()
        exact = validate_compact_result({"retirements": [], "brief": body}, packet, filtered_reasons=counts)
        self.assertEqual((len(exact.brief_json.encode()), json.loads(exact.brief_json), counts), (10000, body, {}))

        over = {"preferences": profile + "x", "workstreams": [
            {"project": p.key, "summary": summary + "x"} for p in reversed(projects)]}
        result = validate_compact_result({"retirements": [], "brief": over}, packet, filtered_reasons=counts)
        checked = json.loads(result.brief_json)
        keys = [item["project"] for item in checked["workstreams"]]
        self.assertEqual((result.limited, counts), (True, {"truncated": 1}))
        self.assertEqual(keys, [p.key for p in projects[:5]])
        self.assertLessEqual(size(checked), 10000)
        self.assertLessEqual(size(checked["preferences"]), 3200)
        self.assertTrue(checked["preferences"].endswith("…"))
        for item in checked["workstreams"]:
            self.assertLessEqual(len(item["summary"].encode()), 1200)
            self.assertTrue(item["summary"].endswith("…"))

    def test_project_budget_keeps_short_sections_and_clips_long_sections_safely(self):
        """
        四栏共享规范 JSON 预算，完整句优先，无标点时保留 UTF-8 前缀；空栏用占位。

        @return 无。
        """
        packet = self.packet(4)
        sections = {"position": "必须保留这一整句。\n" + "望" * 6500,
                    "architecture": "核验", "deliverables": "", "open_items": '"\\' * 3000 + "𠀀" * 2000}
        counts = Counter()
        result = validate_compact_result({"retirements": [], "brief": sections}, packet, filtered_reasons=counts)
        body = json.loads(result.brief_json)
        self.assertEqual((body["position"], body["architecture"], body["deliverables"]),
                         ("必须保留这一整句。", "核验", "暂无可核实记录。"))
        self.assertTrue(body["open_items"].endswith("…"))
        self.assertGreater(len(body["open_items"]), 2000)
        self.assertLessEqual(len(result.brief_json.encode()), 20000)
        self.assertEqual((result.limited, counts), (True, {"truncated": 1}))

    def test_retirement_limits_and_invalid_relationships(self):
        """
        五个额度边界和关系矩阵只保留首条有效关系；反向链与跨项目同样无效。

        @return 无。
        """
        for size, maximum in ((3, 0), (4, 1), (8, 2), (80, 20), (100, 20)):
            packet = self.packet(size)
            self.assertEqual(packet.payload()["max_retirements"], maximum)
            target = min(8, size) if size <= 8 else size
            start = 9 if size >= 80 else 1
            rows = [{"old_id": f"a{i}", "replaced_by": f"a{target}"} for i in range(start, start + maximum)]
            counts = Counter()
            extra = {"old_id": f"a{start + maximum}", "replaced_by": f"a{target}"}
            accepted = validate_compact_result(candidate(packet.payload(), [*rows, extra]), packet, filtered_reasons=counts)
            self.assertEqual((len(accepted.retirements), counts), (maximum, {"invalid_retirement": 1}))
        packet = self.packet(12)
        for pairs, expected in ((((1, 99),), ()), (((1, 7),), ()), (((2, 1),), ()), (((1, 1),), ()), (((8, 9),), ()),
                                (((1, 2), (1, 3)), ((1, 2),)), (((1, 2), (2, 3)), ((1, 2),)),
                                (((2, 3), (1, 2)), ((2, 3),)), (((1, 2), (2, 1)), ((1, 2),))):
            rows = [{"old_id": f"a{a}", "replaced_by": f"a{b}"} for a, b in pairs]
            counts = Counter()
            with self.subTest(pairs=pairs):
                accepted = validate_compact_result(candidate(packet.payload(), rows), packet, filtered_reasons=counts)
                self.assertEqual([(r.old_id, r.replaced_by) for r in accepted.retirements], list(expected))
                self.assertEqual(counts, {"invalid_retirement": 1})
        first, second = packet.facts[:2]
        other = CompactFact(second.id, second.alias, 43, second.kind, second.origin, second.text, second.digest, second.occurred_at, AT)
        cross = CompactPacket(packet.project, (first, other, *packet.facts[2:]))
        result = validate_compact_result(candidate(cross.payload(), [{"old_id": "a1", "replaced_by": "a2"}]), cross)
        self.assertEqual(result.retirements, ())

    def test_compact_whole_failures_and_safe_output_paths(self):
        """
        缺字段、全空、非法 JSON 或硬敏感整份拒绝；可脱敏路径和扩展字段不误拒。

        @return 无。
        """
        packet = self.packet(8)
        relation = {"old_id": "a1", "replaced_by": "a8"}
        valid = candidate(packet.payload(), [relation])
        secret = "Bearer " + "fixtureonly0011223344556677"
        cases = [(raw, "json_invalid") for raw in ('{', '{"retirements":[],"retirements":[],"brief":{}}',
                                                   '{"retirements":[],"brief":NaN}', '{"brief":{}}[]')]
        cases += [(value, "schema_invalid") for value in ({**valid, "retirements": {}}, {**valid, "brief": {}},
                  {**valid, "brief": {**PROJECT_BODY, "position": "\ud800"}},
                  {**valid, "brief": dict.fromkeys(PROJECT_BODY, "暂无可核实记录。")} )]
        cases += [({**valid, "brief": {**PROJECT_BODY, "position": secret}}, "sensitive_output"),
                  ({**valid, "retirements": [{**relation, "old_id": "a99", "reason": secret}]}, "sensitive_output")]
        for value, cause in cases:
            counts = Counter()
            with self.subTest(cause=cause), self.assertRaises(EmemError) as refused:
                validate_compact_result(value, packet, filtered_reasons=counts)
            self.assertEqual((refused.exception.code, counts), ("E_CANDIDATE_INVALID", {cause: 1}))
        paths = {"position": "打开 /Users" + "/fixture/a.py", "architecture": "读取 /home" + "/fixture/b.py",
                 "deliverables": "复核 C:\\Users" + r"\fixture\c.py", "open_items": "  "}
        fenced = "  ```JSON\r\n" + json.dumps({**valid, "brief": {**paths, "ignored": []}}, ensure_ascii=False) + "\r\n```  "
        accepted = validate_compact_result(fenced, packet)
        self.assertEqual((len(accepted.retirements), json.loads(accepted.brief_json)), (1, {
            "position": "打开 ~/a.py", "architecture": "读取 ~/b.py", "deliverables": r"复核 ~\c.py",
            "open_items": "暂无可核实记录。",
        }))

    def test_no_fabricated_profile_and_first_valid_workstream_wins(self):
        """
        无实发画像时第一栏只给占位；空、非法类型和重复主线各计首因。

        @return 无。
        """
        packet = CompactPacket("global", projects=(CompactProject("p_visible", (), AT),))
        rows = [{"project": "p_visible", "summary": "  "}, {"project": "p_visible", "summary": None},
                {"project": "p_visible", "summary": "合法主线。", "ignored": 1},
                {"project": "p_visible", "summary": "后到重复。"}, {"project": "p_unknown", "summary": "无真实项目。"}]
        counts = Counter()
        result = validate_compact_result({"retirements": [], "brief": {"preferences": "模型生成的画像。", "workstreams": rows}},
                                         packet, filtered_reasons=counts)
        self.assertEqual((counts, result.limited), ({"invalid_workstream": 4}, False))
        self.assertEqual(json.loads(result.brief_json), {"preferences": "暂无可核实记录。", "workstreams": [
            {"project": "p_visible", "summary": "合法主线。"},
        ]})
        supported = CompactPacket("global", self.packet(1).facts, packet.projects)
        with self.assertRaises(EmemError) as empty:
            validate_compact_result({"retirements": [], "brief": {"preferences": "", "workstreams": []}}, supported)
        self.assertEqual(empty.exception.details["reason"], "schema_invalid")
