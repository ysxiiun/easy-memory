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
from easy_memory.util import DAY_MS, canonical_json, now_ms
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

    def test_v031_b0_06_mixed_source_message_supports_each_profile_clause(self):
        """
        同一真实来源摘录中的本仓规则不连带阻断其他两个画像，在三种整理模式分别核对。

        @return 无。
        """
        personal, local, shared = "我偏好中文回复。", "本仓必须使用 Java 17。", "所有项目提交前必须复核。"
        self._assert_mixed_profile(personal + local + shared, personal, local, shared)

    def test_v031_b1_03_semicolon_separates_independent_profile_clauses(self):
        """
        中英文分号分隔的混合消息形成独立事实，三种模式均只上浮非局部画像。

        @return 无。
        """
        self._assert_mixed_profile("我偏好中文回复；本仓必须使用 Java 17;所有项目提交前必须复核。",
                                   "我偏好中文回复", "本仓必须使用 Java 17", "所有项目提交前必须复核。")

    def _assert_mixed_profile(self, message: str, personal: str, local: str, shared: str) -> None:
        """
        用真实采集、蒸馏与整理逐级核对混合消息的底表和外发画像。

        @param message 完整合成真人消息。
        @param personal 独立个人偏好正文。
        @param local 仅作用于本仓的工程规则。
        @param shared 可跨项目共用的规则。
        @return 无。
        """
        from easy_memory.compact import compact
        from easy_memory.distill import distill
        from easy_memory.scan import scan

        cfg, con = self.memory()
        self.source().thread(text=message)
        at = AT + 1_400_000
        scan(con, cfg, at)
        scan(con, cfg, at + 1)
        self.assertEqual(distill(con, cfg, at + 2, clock=lambda: at + 2)["facts_created"], 3)
        self.assertCountEqual(self.ws.query("SELECT kind,body,status FROM facts"),
                              [("preference", personal, "active"), ("rule", local, "active"), ("rule", shared, "active")])
        sql = "SELECT brief_json,mode FROM briefs WHERE project_id=1"
        self.assertEqual(compact(con, cfg, at + 3, force=True, clock=lambda: at + 3)["refreshed"], 2)
        body, mode = self.ws.query(sql)[0]
        self.assertEqual((json.loads(body)["preferences"].splitlines(), mode), ([personal, shared], "local"))

        with HTTPStub() as server:
            cfg = self.ws.configure(distill={"provider": "openai_compatible", "openai_compatible":
                                    {"base_url": server.base, "model": "fixture-model"}})
            for i, response in enumerate((valid_response, lambda _: completion({"unexpected": True}))):
                server.respond = response
                now = at + 4 + i
                report = compact(con, cfg, now, selected=1, force=True, clock=lambda: now)
                self.assertEqual((report["provider_calls"], report["fallback"], report["items"][0]["action"]),
                                 (1, 0, "skip" if i else "external"))
                body, actual = self.ws.query(sql)[0]
                self.assertEqual((json.loads(body)["preferences"].splitlines(), actual), ([personal, shared], "external"))
                req = request_body(server.requests[-1][3])
                self.assertEqual([f["text"] for f in req["facts"]], [personal, shared])
                self.assertIn(local, req["projects"][0]["brief"]["architecture"])

    def test_model_profile_accepts_natural_summary_and_fills_only_empty_profile(self):
        """
        真实 HTTP 候选允许归纳、重排或省略实发画像；只有留空时使用实发正文补齐。

        @return 无。
        """
        from easy_memory.compact import compact

        cfg, con = self.memory()
        pid = register_project(con, ProjectRef("manual", "profile-proof", "合成工程", self.ws.project))
        p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        portrait, rule, local = "我长期使用 macOS。", "所有项目必须先确认。", "本仓必须使用 Java 17。"
        add_fact(con, cfg, p, Kind.PREFERENCE, portrait, AT)
        add_fact(con, cfg, p, Kind.RULE, rule, AT)
        add_fact(con, cfg, p, Kind.RULE, local, AT)
        with HTTPStub() as server:
            cfg = self.ws.configure(distill={"provider": "openai_compatible", "openai_compatible":
                                    {"base_url": server.base, "model": "fixture-model"}})
            rebuilt = portrait + "\n" + rule
            summary = "长期使用 macOS，跨项目执行前先确认。"
            cases = (("", rebuilt), ("暂无可核实记录。", rebuilt), (summary, summary),
                     (rule + portrait, rule + portrait), (portrait, portrait))
            for i, (model_profile, expected_profile) in enumerate(cases):
                def respond(payload):
                    """
                    返回结构合规但内容不同的模型第一栏，以及合法主线。

                    @param payload 当轮实发全局请求。
                    @return 已知用量的模拟响应。
                    """
                    packet = request_body(payload)
                    self.assertEqual([f["text"] for f in packet["facts"]], [portrait, rule])
                    result = candidate(packet)
                    result["brief"]["preferences"] = model_profile
                    return completion(result)

                server.respond = respond
                now = AT + i + 1 + (i // 5) * DAY_MS
                report = compact(con, cfg, now, selected=1, force=True, clock=lambda: now)
                with self.subTest(profile=model_profile):
                    self.assertEqual((report["provider_calls"], report["fallback"], len(server.requests)), (1, 0, i + 1))
                    raw, mode = self.ws.query("SELECT brief_json,mode FROM briefs WHERE project_id=1")[0]
                    result = json.loads(raw)
                    self.assertEqual(mode, "external")
                    self.assertEqual(result["preferences"], expected_profile)
                    self.assertEqual(result["workstreams"][0]["summary"], "合成主线")

    def test_v031_b0_08_closed_task_headings_do_not_signal_pending(self):
        """
        工单号及纯标题的显式关闭可关联旧待办，否定和疑问仍保留为未闭环。

        @return 无。
        """
        from easy_memory.compact import compact
        from easy_memory.util import DAY_MS

        cfg, con = self.memory()
        pid = register_project(con, ProjectRef("manual", "task-title", "任务工程", self.ws.project))
        p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        closed = ("待办 OPS-100 核对数据。", "待办：备份仓库。")
        pending = ("【已完成】待办 OPS-101 尚未确认结果。", "【已完成】待办 OPS-102 是否完成核验？",
                   "【已关闭】待办 OPS-103 仍需跟进清理。")
        for title in closed:
            add_fact(con, cfg, p, Kind.TASK, title, AT)
            add_fact(con, cfg, p, Kind.TASK, "【已完成】" + title, AT + DAY_MS)
        for title in pending:
            add_fact(con, cfg, p, Kind.TASK, title, AT + DAY_MS)
        for elapsed in (2, 60):
            now = AT + elapsed * DAY_MS
            compact(con, cfg, now, force=True, clock=lambda: now)
            body = json.loads(self.ws.query("SELECT brief_json FROM briefs WHERE project_id=?", (pid,))[0][0])
            self.assertTrue(all(title in body["open_items"] for title in pending))
            for title in closed:
                self.assertNotIn(title, body["open_items"])
                self.assertEqual(("【已完成】" + title) in body["deliverables"], elapsed == 2)
        self.assertEqual(self.ws.query("SELECT count(*) FROM facts WHERE status='active'"), [(7,)])

    def test_v031_b1_05_trailing_closed_status_overrides_only_the_task_heading(self):
        """
        从真人采集到双层简报，带标题的后置闭环关联原工单，真实待办仍长期保留。

        @return 无。
        """
        from easy_memory.compact import compact
        from easy_memory.distill import distill
        from easy_memory.scan import scan
        from easy_memory.util import DAY_MS

        cfg, con = self.memory()
        source = self.source()
        old = ("待办 OPS-110 核验订单。", "待办：OPS-102 核对清单。")
        closed = ("待办 OPS-110 核验订单已完成。", "待办：OPS-102 已关闭。")
        pending = ("待办 OPS-113 已完成核验，仍需跟进。", "待办：OPS-114 已关闭子项，未完成归档。")
        source.thread("initial-orders", text="".join(old))
        source.thread("updated-orders", at=AT + DAY_MS, text="".join(closed + pending))
        now = AT + 2 * DAY_MS
        scan(con, cfg, now)
        scan(con, cfg, now + 1)
        self.assertEqual(distill(con, cfg, now + 2, clock=lambda: now + 2)["facts_created"], 6)
        for at in (now + 3, AT + 60 * DAY_MS):
            compact(con, cfg, at, force=True, clock=lambda: at)
            project = json.loads(self.ws.query("SELECT brief_json FROM briefs WHERE project_id<>1")[0][0])
            self.assertCountEqual(project["open_items"].splitlines(), pending)
            for text in closed:
                self.assertEqual(text in project["deliverables"], at < AT + 21 * DAY_MS)
            for text in old:
                self.assertFalse(any(text in section for section in project.values()))
        overview = json.loads(self.ws.query("SELECT brief_json FROM briefs WHERE project_id=1")[0][0])
        self.assertNotIn("OPS-110", overview["workstreams"][0]["summary"])
        self.assertNotIn("OPS-102", overview["workstreams"][0]["summary"])

    def test_number_lists_remain_a_local_summary_heuristic(self):
        """
        本地主线继续略过编号表，合法 HTTP 候选不因排版或多编号被拒绝。

        @return 无。
        """
        from easy_memory.compact import compact
        from easy_memory.search import search

        cfg, con = self.memory()
        pid = register_project(con, ProjectRef("manual", "number-topics", "检查空间", self.ws.project))
        p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        for kind, fact in ((Kind.DECISION, "发布单号：712301、712302。"),
                           (Kind.DECISION, "变更单号：912345、912346。"),
                           (Kind.NOTE, "【设备】新系统进入稳定期。"), (Kind.NOTE, "【体检】已预约年度检查。")):
            add_fact(con, cfg, p, kind, fact, AT)
        compact(con, cfg, AT, force=True, clock=lambda: AT)
        sql = "SELECT brief_json FROM briefs WHERE project_id=?"
        project = json.loads(self.ws.query(sql, (pid,))[0][0])
        self.assertIn("712301、712302", project["architecture"])
        self.assertIn("912345、912346", project["architecture"])
        self.assertIn("712301、712302", search(con, cfg, "712301", AT)["items"][0]["summary"])
        local = json.loads(self.ws.query(sql, (1,))[0][0])
        summary = local["workstreams"][0]["summary"]
        self.assertIn("【设备】", summary)
        self.assertIn("【体检】", summary)
        self.assertNotIn("712301", summary)
        self.assertNotIn("912345", summary)

        with HTTPStub() as server:
            def respond(payload):
                """
                在阐述几个主题时保留模型给出的实际编号列表。

                @param payload loopback 服务收到的完整请求。
                @return 带编号清单的合成响应。
                """
                result = candidate(request_body(payload))
                result["brief"]["workstreams"][0]["summary"] = "【发布单号】712301、712302。\n【变更单号】：912345、912346。"
                return completion(result)

            server.respond = respond
            cfg = self.ws.configure(distill={"provider": "openai_compatible", "openai_compatible":
                                    {"base_url": server.base, "model": "fixture-model"}})
            report = compact(con, cfg, AT + 1, selected=1, force=True, clock=lambda: AT + 1)
            self.assertEqual((report["provider_calls"], report["fallback"], report["filtered_reasons"]), (1, 0, {}))
            result = json.loads(self.ws.query(sql, (1,))[0][0])
            self.assertEqual(result["workstreams"][0]["summary"], "【发布单号】712301、712302。\n【变更单号】：912345、912346。")

    def test_external_summary_accepts_plain_details_that_local_summary_omits(self):
        """
        本地仍择要省略编号和主题日志，外部主线不会因为相同词汇而整份回退。

        @return 无。
        """
        from easy_memory.compact import compact
        from easy_memory.search import search

        cfg, con = self.memory()
        pid = register_project(con, ProjectRef("manual", "plain-noise", "检查空间", self.ws.project))
        p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        lists = ("发布单号为 712301、712302。", "发布单号：723301 723302 723303。", "变更编号是 912345 912346。")
        log = "【日志】ERROR jobFailureMarker"
        facts = (*lists, log + ". DetailContinuation", "日志：WARN systemTraceMarker")
        safe = "发布 2024 2025 两年的维护计划，版本为 2025.10 和 2026.02。"
        for text in [*facts, safe]:
            add_fact(con, cfg, p, Kind.NOTE, text, AT)
        compact(con, cfg, AT, force=True, clock=lambda: AT)
        sql = "SELECT brief_json,mode FROM briefs WHERE project_id=?"
        project = json.loads(self.ws.query(sql, (pid,))[0][0])
        self.assertTrue(all(text in project["position"] for text in facts))
        for label in ("712301", "723303", "912345", "jobFailureMarker"):
            hits = search(con, cfg, label, AT)["items"]
            self.assertTrue(any(label in hit["summary"] for hit in hits), label)
        body, mode = self.ws.query(sql, (1,))[0]
        baseline = json.loads(body)
        self.assertEqual((baseline["workstreams"][0]["summary"], mode), (safe, "local"))

        with HTTPStub() as server:
            cfg = self.ws.configure(distill={"provider": "openai_compatible", "openai_compatible":
                                    {"base_url": server.base, "model": "fixture-model"}}, budget={"failure_threshold": 10})
            for i, text in enumerate((*lists, log, safe), start=1):
                def respond(payload):
                    """
                    返回单个对照候选，避免同时命中另一种噪声规则掩盖问题。

                    @param payload 本机兼容 API 的原始请求。
                    @return 除主线正文外结构合规的响应。
                    """
                    result = candidate(request_body(payload))
                    result["brief"]["workstreams"][0]["summary"] = text
                    return completion(result)

                server.respond = respond
                at = AT + i
                report = compact(con, cfg, at, selected=1, force=True, clock=lambda: at)
                raw, mode = self.ws.query(sql, (1,))[0]
                with self.subTest(summary=text):
                    self.assertEqual((report["provider_calls"], report["reasons"], report["filtered_reasons"]), (1, {}, {}))
                    self.assertEqual((json.loads(raw)["workstreams"][0]["summary"], mode), (text, "external"))

    def test_v031_ac03_full_global_body_and_entries_fit_final_cli_json(self):
        """
        用真实 CLI 验证满额正文、长展示名、十个入口和健康提示共同计量。

        @return 无。
        """
        from easy_memory.compact import compact

        cfg, con = self.memory()
        at = now_ms() - 100
        keys = []
        for i in range(12):
            root = self.ws.project / f"fixture-{i}"
            root.mkdir()
            pid = register_project(con, ProjectRef("manual", f"fixture-{i}", '"' * 256, root))
            project = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            keys.append(project["project_key"])
            add_fact(con, cfg, project, Kind.NOTE, '"' * 200 + "有效入口", at - i)
        global_project = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        for i in range(3):
            add_fact(con, cfg, global_project, Kind.PREFERENCE, f"配置 {i}：" + "核" * 326, at - i)
        compact(con, cfg, at, force=True, clock=lambda: at)
        saved = json.loads(self.ws.query("SELECT brief_json FROM briefs WHERE project_id=1")[0][0])
        body = {"preferences": saved["preferences"], "workstreams": [{"project": k, "summary": "状" * 168} for k in keys]}
        size = lambda value: len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())
        remaining = 10000 - size(body)
        self.assertGreater(remaining, 0)
        body["workstreams"][-1]["summary"] += "态" * (remaining // 3) + "x" * (remaining % 3)
        self.assertLessEqual(len(body["workstreams"][-1]["summary"].encode()), 1200)
        encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        self.assertEqual(len(encoded.encode()), 10000)
        con.execute("UPDATE briefs SET brief_json=? WHERE project_id=1", (encoded,))
        brief, raw = self.ws.call("brief")
        self.assertTrue(raw.endswith(b"\n"))
        self.assertLessEqual(len(raw), 40000)
        self.assertGreater(len(raw), 16000)
        self.assertEqual(brief["health_warning"]["code"], "never_synced")
        self.assertEqual([p["project"] for p in brief["projects"]], keys[:10])
        self.assertEqual([p["project"] for p in brief["brief"]["workstreams"]], keys)
        self.assertTrue(all(p["project_name"] == '"' * 256 for p in brief["projects"]))

        args = build_parser().parse_args(["brief"])
        with patch("easy_memory.briefs.BRIEF_RESPONSE_BYTES", len(raw) - 1):
            smaller = dispatch(args, self.ws.home, at)
        self.assertEqual(smaller["brief"], brief["brief"])
        self.assertEqual(smaller["projects"][:-1], brief["projects"][:-1])
        self.assertIsNone(smaller["projects"][-1]["summary"])
        with patch("easy_memory.briefs.BRIEF_RESPONSE_BYTES", 2500):
            smallest = dispatch(args, self.ws.home, at)
        self.assertEqual(smallest["projects"], [])
        self.assertTrue(smallest["limited"] and smallest["truncated"])
        prefix = [p["project"] for p in smallest["brief"]["workstreams"]]
        self.assertEqual(prefix, keys[:len(prefix)])

    def test_project_rename_reapplies_display_budget_without_replacing_global_body(self):
        """
        项目改名后展示对象单独超预算，读取整条删减而不改变正式 SQLite 正文。

        @return 无。
        """
        from easy_memory.compact import compact

        cfg, con = self.memory()
        root = self.ws.project
        names = {}
        for i in range(64):
            name = '"' * 256 if i < 63 else "待改名项目"
            pid = register_project(con, ProjectRef("manual", f"rename-{i}", name, root))
            row = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            names[row["project_key"]] = name
            add_fact(con, cfg, row, Kind.NOTE, "合成进展。", AT)
        compact(con, cfg, AT, selected=1, force=True, clock=lambda: AT)
        keys = list(names)
        body = {"preferences": "", "workstreams": [{"project": key, "summary": "进展。"} for key in keys]}
        size = lambda value: len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())
        shown = [{**row, "project_name": names[row["project"]]} for row in body["workstreams"]]
        padding = 37_900 - size({**body, "workstreams": shown})
        self.assertGreater(padding, 0)
        self.assertLessEqual(padding, 3_198)
        whole, remainder = divmod(padding, 3)
        body["preferences"] = "稳" * whole + "x" * remainder
        self.assertLessEqual(size(body), 10_000)
        con.execute("UPDATE briefs SET brief_json=?,limited=0 WHERE project_id=1", (canonical_json(body),))
        saved = self.ws.query("SELECT * FROM briefs WHERE project_id=1")
        args = build_parser().parse_args(["brief", "--global"])
        before = dispatch(args, cfg.home, AT)
        self.assertEqual((size(before["brief"]), len(before["brief"]["workstreams"]), before["limited"]), (37_900, 64, False))

        register_project(con, ProjectRef("manual", "rename-63", '"' * 256, root), config=cfg)
        shown[-1]["project_name"] = '"' * 256
        untrimmed = size({**body, "workstreams": shown})
        self.assertTrue(38_000 < untrimmed < 39_000)
        after = dispatch(args, cfg.home, AT + 1)
        self.assertEqual((after["state"], after["generated_at"], after["limited"]), ("ready", before["generated_at"], True))
        self.assertEqual([row["project"] for row in after["brief"]["workstreams"]], keys[:-1])
        self.assertLessEqual(size(after["brief"]), 38_000)
        self.assertEqual(self.ws.query("SELECT * FROM briefs WHERE project_id=1"), saved)
        self.assertEqual(self.ws.query("SELECT count(*) FROM usage_ledger"), [(0,)])

    def test_display_budget_removes_whole_cold_rows_and_preserves_names(self):
        """
        规范全局正文可容纳全部短摘要，但转义后的本地全名受单独的展示预算约束。

        @return 无。
        """
        from easy_memory.briefs import display_global, fit_global
        from easy_memory.models import CompactResult

        keys = [f"p_fixture_{i:03d}" for i in range(100)]
        names = {key: '"' * 256 for key in keys}
        work = [{"project": key, "summary": "等待复核。"} for key in keys]
        body = {"preferences": "暂无可核实记录。", "workstreams": work}
        encoded = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        self.assertLessEqual(len(encoded.encode()), 10000)
        result = fit_global(CompactResult(encoded), names)
        visible = display_global(json.loads(result.brief_json), names)
        rows = visible["workstreams"]
        self.assertTrue(result.limited)
        self.assertEqual([r["project"] for r in rows], keys[:len(rows)])
        self.assertTrue(all(row["project_name"] == '"' * 256 for row in rows))
        size = lambda value: len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())
        self.assertLessEqual(size(visible), 38000)
        self.assertGreater(size({**visible, "workstreams": [*rows, {**work[len(rows)], "project_name": '"' * 256}]}), 38000)

    def test_v031_ac04_local_never_fills_gap_with_short_cold_project(self):
        """
        构造装不下的热项和可以填空的冷项，核对同毫秒顺序及单项目下钻。

        @return 无。
        """
        from easy_memory.compact import compact

        cfg, con = self.memory()
        at = now_ms() - 100
        hot, tail = [], None
        for i in range(14):
            pid = register_project(con, ProjectRef("manual", f"recency-{i}", f"合成工程 {i}", self.ws.project))
            p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            text = "况" * 254 + "。" if i < 13 else "冷尾。"
            if i < 13:
                hot.append(p["project_key"])
            else:
                tail = p["project_key"]
            add_fact(con, cfg, p, Kind.NOTE, text, at - max(0, i - 1))
        expected = [*sorted(hot[:2]), *hot[2:12]]
        compact(con, cfg, at, force=True, clock=lambda: at)
        global_brief = self.ws.call("brief", "--global")[0]
        self.assertTrue(global_brief["limited"])
        self.assertEqual(global_brief["active_projects"], 14)
        self.assertEqual([row["project"] for row in global_brief["brief"]["workstreams"]], expected)
        (stored,), = self.ws.query("SELECT brief_json FROM briefs WHERE project_id=1")
        candidate_body = json.loads(stored)
        candidate_body["workstreams"].append({"project": tail, "summary": "冷尾。"})
        self.assertLessEqual(len(json.dumps(candidate_body, ensure_ascii=False, separators=(",", ":")).encode()), 10000)
        self.assertEqual(self.ws.call("brief", "--project", tail)[0]["brief"]["position"], "冷尾。")
        self.assertEqual(len(self.ws.call("search", "冷尾", "--project", tail)[0]["items"]), 1)

    def test_v031_ac16_closed_tasks_do_not_reopen_after_their_window(self):
        """
        保留老决策、否定或疑问形式的未闭环任务和待补材料事故，不复现已关闭旧待办。

        @return 无。
        """
        from easy_memory.compact import compact

        cfg, con = self.memory()
        pid = register_project(con, ProjectRef("manual", "durable-tasks", "任务空间", self.ws.project))
        p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        day = 86_400_000
        samples = ((Kind.DECISION, "核心决策统一使用本机存储。", AT),
                   (Kind.TASK, "待办 OPS-510 核对修复记录。", AT),
                   (Kind.TASK, "【已完成】OPS-510 核对修复记录。", AT + 37 * day),
                   (Kind.TASK, "OPS-512 尚未完成防回归。", AT),
                   (Kind.TASK, "确认 OPS-513 是否完成归档。", AT),
                   (Kind.INCIDENT, "报销仍待补交凭证。", AT))
        for kind, text, when in samples:
            add_fact(con, cfg, p, kind, text, when)
        for elapsed in (40, 60):
            now = AT + elapsed * day
            compact(con, cfg, now, force=True, clock=lambda: now)
            args = build_parser().parse_args(["brief", "--project", p["project_key"]])
            brief = dispatch(args, self.ws.home, now)["brief"]
            self.assertIn("核心决策", brief["architecture"])
            for marker in ("OPS-512", "OPS-513", "报销仍待补交"):
                self.assertIn(marker, brief["open_items"])
            self.assertNotIn("OPS-510", brief["open_items"])
            self.assertEqual("OPS-510" in brief["deliverables"], elapsed == 40)
        self.assertEqual(self.ws.query("SELECT count(*) FROM facts WHERE status='active'"), [(6,)])

    def test_window_and_legacy_hash_keep_formal_body_except_empty_scope(self):
        """
        部分跨窗与指纹升级不降级，完整跨窗只清理归零作用域的正文和文件。

        @return 无。
        """
        from easy_memory.compact import compact

        cfg, con = self.memory()
        projects = []
        for i in range(2):
            pid = register_project(con, ProjectRef("manual", f"policy-{i}", f"兼容工程{i}", self.ws.project))
            p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            projects.append(p)
            add_fact(con, cfg, p, Kind.NOTE, f"一次性记录 {i}", AT)
        lasting, rolling = projects
        add_fact(con, cfg, lasting, Kind.RULE, "保留独立长期规范", AT)
        before = AT + 21 * 86_400_000
        compact(con, cfg, before, force=True, clock=lambda: before)
        render_all(con, cfg, before)
        path = self.ws.home / "views/projects" / rolling["project_key"] / "BRIEF.md"
        self.assertTrue(path.exists())
        con.execute("UPDATE briefs SET source_hash=? WHERE project_id=?", ("0" * 64, lasting["id"]))

        with HTTPStub() as server:
            cfg = self.ws.configure(distill={"provider": "openai_compatible", "openai_compatible":
                                    {"base_url": server.base, "model": "fixture-model"}})
            now = before + 1
            snapshot = self.ws.snapshot()
            for p, state in ((lasting, "ready"), (rolling, "empty")):
                args = build_parser().parse_args(["brief", "--project", p["project_key"]])
                result = dispatch(args, cfg.home, now)
                self.assertEqual(result["state"], state)
                if p == lasting:
                    self.assertEqual((result["active_facts"], result["mode"]), (1, "local"))
                    self.assertIn("一次性记录 0", result["brief"]["position"])
                else:
                    self.assertIsNone(result["brief"])
            self.assertEqual(self.ws.snapshot(), snapshot)
            compact_result = compact(con, cfg, now, clock=lambda: now)
            self.assertEqual((compact_result["provider_calls"], compact_result["provisional"]), (0, 0))
            self.assertEqual(self.ws.query("SELECT brief_json FROM briefs WHERE project_id=?", (rolling["id"],)), [(None,)])
            self.assertGreaterEqual(render_all(con, cfg, now)["removed"], 1)
            self.assertFalse(path.exists())
            quiet = compact(con, cfg, now + 1, clock=lambda: now + 1)
            self.assertEqual((quiet["provider_calls"], quiet["provisional"], quiet["refreshed"]), (0, 0, 0))
            self.assertEqual(server.requests, [])
            self.assertEqual(self.ws.query("SELECT count(*) FROM usage_ledger"), [(0,)])

    def test_legacy_global_fingerprint_distinguishes_cropping_from_scope_change(self):
        """
        按 v0.3.2 协议造正式正文，区分纯升级、恢复可见与隐藏已裁主线。

        @return 无。
        """
        from easy_memory.briefs import collect_inputs
        from easy_memory.util import digest

        cfg, con = self.memory()
        children = []
        for name, occurred_at in (("legacy-head", AT + 1), ("legacy-tail", AT)):
            pid = register_project(con, ProjectRef("manual", name, name, self.ws.project))
            project = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            add_fact(con, cfg, project, Kind.NOTE, "旧版合成进展。", occurred_at)
            state = con.execute("""
                SELECT f.id,f.digest,f.kind,f.origin,f.valid_from,f.valid_to,f.expires_at,f.occurred_at,f.recorded_at,0,
                       e.id,e.content_hash
                FROM facts f JOIN fact_evidence fe ON f.id=fe.fact_id JOIN source_events e ON e.id=fe.event_id
                WHERE f.project_id=?
                """, (pid,)).fetchone()
            # 旧版将无会话的清洁人工证据计为非 ready，且此夹具没有项目简报。
            proof = (*state[-2:], "manual", 1, 0, False, None, None, None, None, True, 0, 0)
            fingerprint = digest([2, "dualtrack-v3", tuple(project), [(state[:-2], [proof])]])
            children.append((project["project_key"], fingerprint, digest(None)))

        global_project = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        global_hash = digest([2, "dualtrack-v3", tuple(global_project), []])
        brief = {"preferences": "", "workstreams": [{"project": children[0][0], "summary": "旧版合成进展。"}]}
        for prior, visible, limited, dirty in (
                (1, 1, False, False), (1, 2, False, True),
                (1, 1, True, False), (1, 2, True, True),
                (2, 2, True, False), (2, 1, True, True)):
            with self.subTest(prior=prior, visible=visible, limited=limited):
                old = digest([global_hash, children[:prior]])
                con.execute("""
                    INSERT OR REPLACE INTO briefs(project_id,brief_json,source_hash,generated_at,provider,mode,limited,last_compacted_at)
                    VALUES(1,?,?,?,'rule_only','local',?,?)
                    """, (canonical_json(brief), old, AT + 2, limited, AT + 2))
                cfg = self.ws.configure(source={"ignore_projects": ["id:legacy-tail"] if visible == 1 else []})
                now = AT + DAY_MS
                actual = collect_inputs(con, cfg, now)[1]
                self.assertEqual(actual.body, brief)
                self.assertFalse(actual.matches_input)
                self.assertEqual(actual.global_dirty, dirty)
                self.assertEqual(actual.global_trigger(cfg, now), "daily" if dirty else "not_due")

    def test_hidden_profile_without_workstream_requires_safe_rebuild(self):
        """
        隐藏已参与画像但未列为主线的项目时立即拒读；安全重建后新范围持续可读。

        @return 无。
        """
        from easy_memory.compact import compact

        cfg, con = self.memory()
        visible, hidden = [register_project(con, ProjectRef("manual", name, name, self.ws.project))
                           for name in ("visible-profile", "hidden-profile")]
        p, q = [con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone() for pid in (visible, hidden)]
        add_fact(con, cfg, p, Kind.PREFERENCE, "习惯查看简洁验收结果。", AT)
        marker = "长期使用合成设备。"
        add_fact(con, cfg, q, Kind.PREFERENCE, marker, AT)
        parser = build_parser()
        args = parser.parse_args(["brief", "--global"])

        def omit_hidden(payload):
            """
            保留画像，但不输出隐藏项目的主线。

            @param payload 真实 loopback 收到的请求。
            @return 合成候选和可信用量。
            """
            result = candidate(request_body(payload))
            result["brief"]["workstreams"] = [entry for entry in result["brief"]["workstreams"]
                                                if entry["project"] == p["project_key"]]
            return completion(result)

        with HTTPStub() as server:
            server.respond = omit_hidden
            options = {"provider": "openai_compatible", "openai_compatible": {"base_url": server.base, "model": "fixture-model"}}
            cfg = self.ws.configure(distill=options)
            compact(con, cfg, AT, selected=1, clock=lambda: AT)
            prior = dispatch(args, cfg.home, AT)["brief"]
            self.assertIn(marker, prior["preferences"])
            self.assertEqual([entry["project"] for entry in prior["workstreams"]], [p["project_key"]])
            render_all(con, cfg, AT)

            cfg = self.ws.configure(distill=options, source={"ignore_projects": ["id:hidden-profile"]})
            before = self.ws.snapshot()
            blocked = dispatch(args, cfg.home, AT + 1)
            self.assertEqual((blocked["state"], blocked["brief"]), ("pending", None))
            status = dispatch(parser.parse_args(["status"]), cfg.home, AT + 1)["briefs"]
            self.assertEqual((status["global_pending"], status["global_due"]), (True, False))
            self.assertEqual(self.ws.snapshot(), before)
            self.assertEqual(len(server.requests), 1)
            render_all(con, cfg, AT + 1)
            self.assertFalse((cfg.home / "views/global/BRIEF.md").exists())
            at = AT + DAY_MS
            report = compact(con, cfg, at, selected=1, clock=lambda: at)
            self.assertEqual((report["items"][0]["trigger"], report["refreshed"]), ("daily", 1))
            add_fact(con, cfg, p, Kind.PREFERENCE, "另一条现行画像。", at + 1)
            safe = dispatch(args, cfg.home, at + 1)
            self.assertEqual(safe["state"], "ready")
            self.assertNotIn(marker, json.dumps(safe, ensure_ascii=False))
            self.assertNotIn(marker, server.requests[-1][3]["messages"][1]["content"])
            self.assertEqual(self.ws.query("SELECT * FROM brief_baseline WHERE project_id=1"), [])

    def test_v031_ac12_profile_independent_of_project_tail_and_deduplicated(self):
        """
        画像来自全体可见项目，冷项目显式裁掉后仍保留，排除局部工程约定。

        @return 无。
        """
        from easy_memory.compact import compact

        cfg, con = self.memory()
        profile, cross, local = "我长期使用 macOS。", "所有项目提交前必须复核。", "本仓必须使用 Java 17。"
        cold_key = None
        for i in range(15):
            pid = register_project(con, ProjectRef("manual", f"profile-{i}", f"合成画像 {i}", self.ws.project))
            p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            add_fact(con, cfg, p, Kind.NOTE, "况" * 254 + "。", AT + 200 - i)
            if i in (13, 14):
                add_fact(con, cfg, p, Kind.PREFERENCE, profile, AT + 100 - i)
                add_fact(con, cfg, p, Kind.RULE, local, AT + 80 - i)
            if i == 14:
                cold_key = p["project_key"]
                add_fact(con, cfg, p, Kind.RULE, cross, AT)
        def get_global():
            """
            读取独立数据库连接提供的正式正文。

            @return 当前全局简报 JSON 对象。
            """
            return json.loads(self.ws.query("SELECT brief_json FROM briefs WHERE project_id=1")[0][0])

        at = AT + 300
        compact(con, cfg, at, force=True, clock=lambda: at)
        brief = get_global()
        self.assertEqual(brief["preferences"].splitlines(), [profile, cross])
        self.assertNotIn(local, brief["preferences"])
        self.assertNotIn(cold_key, [r["project"] for r in brief["workstreams"]])
        self.assertEqual(self.ws.query("SELECT count(*) FROM brief_baseline WHERE project_id=1"), [(0,)])
        with HTTPStub() as server:
            def omit(payload):
                """
                模型省略第一栏，验证核心从已出包画像确定性补齐。

                @param payload 本机伪服务收到的完整请求。
                @return 合法留空的第一栏与一个热项目。
                """
                packet = request_body(payload)
                self.assertEqual([f["text"] for f in packet["facts"]], [profile, cross])
                content = candidate(packet)
                content["brief"]["preferences"] = "暂无可核实记录。"
                content["brief"]["workstreams"] = content["brief"]["workstreams"][:1]
                return completion(content)

            server.respond = omit
            cfg = self.ws.configure(distill={"provider": "openai_compatible", "openai_compatible":
                                    {"base_url": server.base, "model": "fixture-model"}})
            result = compact(con, cfg, at, selected=1, force=True, clock=lambda: at)
            self.assertEqual((result["provider_calls"], result["fallback"]), (1, 0))
            self.assertEqual(get_global()["preferences"].splitlines(), [profile, cross])
            saved = self.ws.query("SELECT * FROM briefs WHERE project_id=1")
            server.respond = lambda _: completion({"bad": True})
            result = compact(con, cfg, at + 1, selected=1, force=True, clock=lambda: at + 1)
            self.assertEqual((result["provider_calls"], result["fallback"], result["reasons"]),
                             (1, 0, {"E_CANDIDATE_INVALID": 1}))
            self.assertEqual(self.ws.query("SELECT * FROM briefs WHERE project_id=1"), saved)
            self.assertEqual(self.ws.query("SELECT count(*) FROM brief_baseline WHERE project_id=1"), [(0,)])

    def test_commit_hash_stays_searchable_and_does_not_reject_external_summary(self):
        """
        本地主线择要省略交付细节；外部行内 hash、日志词与多句正文仍允许写入。

        @return 无。
        """
        from easy_memory.compact import compact
        from easy_memory.search import search

        cfg, con = self.memory()
        pid = register_project(con, ProjectRef("manual", "delivery-noise", "合成持续工程", self.ws.project))
        p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        commit = "0123456789abcdef0123456789abcdef01234567"
        details = (f"核对提交 {commit}。", "发布单号：712301、712302。", "ERROR failureMarker")
        add_fact(con, cfg, p, Kind.NOTE, "项目转入稳定运行。", AT)
        add_fact(con, cfg, p, Kind.TASK, "下一步核验验收口径。", AT)
        for text in details:
            add_fact(con, cfg, p, Kind.DECISION, text, AT)
        compact(con, cfg, AT, force=True, clock=lambda: AT)
        project = dispatch(build_parser().parse_args(["brief", "--project", p["project_key"]]), cfg.home, AT)["brief"]
        self.assertTrue(all(text in project["architecture"] for text in details))
        self.assertEqual(len(search(con, cfg, commit, AT)["items"]), 1)
        expected = "项目转入稳定运行。\n下一步核验验收口径。"
        local = dispatch(build_parser().parse_args(["brief", "--global"]), cfg.home, AT)["brief"]
        self.assertEqual(local["workstreams"][0]["summary"], expected)
        external = f"{details[0]}\n{details[2]}。\n项目转入稳定运行。仍需验收。"
        with HTTPStub() as server:
            def noisy(payload):
                """
                返回含 hash、日志词与多句正文的主线，Prompt 仍引导精炼。

                @param payload 本机伪服务收到的完整请求。
                @return 结构合法且无硬敏感内容的候选。
                """
                self.assertIn("全局禁止搬入项目技术实现方案、表名、开关名、单号、提交 hash、日志及具体参数数值",
                              payload["messages"][0]["content"])
                response = candidate(request_body(payload))
                response["brief"]["workstreams"][0]["summary"] = external
                return completion(response)

            server.respond = noisy
            cfg = self.ws.configure(distill={"provider": "openai_compatible", "openai_compatible":
                                    {"base_url": server.base, "model": "fixture-model"}})
            result = compact(con, cfg, AT + 1, selected=1, force=True, clock=lambda: AT + 1)
            self.assertEqual((result["provider_calls"], result["fallback"], result["filtered_reasons"]), (1, 0, {}))
        global_body = dispatch(build_parser().parse_args(["brief", "--global"]), cfg.home, AT + 1)["brief"]
        self.assertEqual(global_body["workstreams"][0]["summary"], external)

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
        self.assertLessEqual(sizes[0][1], 10000)
        self.assertLessEqual(sizes[1][1], 20000)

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
                        entry, reason = manager.reserve(jid, now, 10, 10, model="fixture-model")
                        self.assertIsNone(reason)
                        manager.settle_entry(entry, now, None, "E_PROVIDER_HTTP")
                record_heartbeat(cfg, sync_at=now)
                self.assertEqual(dispatch(args, w.home, now)["health_warning"]["code"], "circuit_open")
                snapshot = w.snapshot()
                preview = dispatch(build_parser().parse_args(["compact", "--force", "--dry-run"]), w.home, now)
                self.assertEqual((preview["estimated_provider_calls"], preview["provider_calls"], preview["refreshed"]), (0, 0, 0))
                dispatch(args, w.home, now)
                self.assertEqual(w.snapshot(), snapshot)
            self.assertEqual(server.requests, [])

    def test_model_fallback_health_is_shared_by_status_and_brief_without_writes(self):
        """
        用同一真实账本核验单独换模、原告警共存、熔断标志和新配置立即隐藏旧状态。

        @return 无。
        """
        w = self.ws
        opts = {"model": "A", "distill_fallback_model": "B", "compact_model": "C"}
        cfg, con = self.memory(distill={"provider": "openai_compatible", "openai_compatible": opts})
        at = AT + 1_500_000
        ledger = BudgetManager(con, cfg)
        with transaction(con):
            entry, _ = ledger.reserve(job(con, 330), at, 12, 4, model="A")
            ledger.settle_entry(entry, at, None, "E_PROVIDER_HTTP")
            ledger.record_fallback("distill", "E_PROVIDER_HTTP", at)
            entry, _ = ledger.reserve(job(con, 331), at, 15, 6, model="B")
            ledger.settle_entry(entry, at, None)
        parser = build_parser()
        brief_args, status_args = parser.parse_args(["brief"]), parser.parse_args(["status"])

        def verify(at, code, *, circuit=False, flagged=False):
            """
            比较两个真实命令在同一时点的告警和阶段状态，确认它们不修改运行目录。

            @param at 查询 UTC 毫秒。
            @param code 应保留的最高级别告警码。
            @param circuit 是否存在一个阶段实际被熔断阻断。
            @param flagged 高优告警是否同时附带熔断标志。
            @return 无。
            """
            before = w.snapshot()
            found = dispatch(status_args, w.home, at)
            brief = dispatch(brief_args, w.home, at)
            self.assertEqual(found["models"], {"distill": {"primary": "A", "fallback": "B"},
                                              "compact": {"primary": "C", "fallback": ""}})
            self.assertEqual(found["model_fallbacks"], brief["model_fallbacks"])
            self.assertEqual(found["health_warning"], brief["health_warning"])
            self.assertEqual(found["health_warning"]["code"], code)
            self.assertIn("已切换至备选 B", found["health_warning"]["message"])
            self.assertIn("请更换首选模型", found["health_warning"]["message"])
            self.assertEqual(found["circuit"]["open"], circuit)
            self.assertEqual(found["health_warning"].get("circuit_open", False), flagged)
            self.assertLessEqual(len((canonical_json(brief) + "\n").encode()), 40000)
            self.assertEqual(w.snapshot(), before)

        verify(at, "never_synced")
        record_heartbeat(cfg, sync_at=at)
        verify(at, "model_fallback")
        self.assertEqual(dispatch(status_args, w.home, at)["sync"]["state"], "healthy")
        verify(at + 600_001, "stale")
        record_heartbeat(cfg, sync_at=at, sync_error="E_SOURCE_DEFERRED")
        verify(at, "degraded")
        with transaction(con):
            for i in range(3):
                entry, _ = ledger.reserve_compact(1, str(i) * 64, at, 8, 2, model="C")
                ledger.settle_entry(entry, at, None, "E_PROVIDER_TIMEOUT")
        record_heartbeat(cfg, sync_at=at)
        verify(at, "circuit_open", circuit=True)
        verify(at + 600_001, "stale", circuit=True, flagged=True)

        for provider, overrides in (("openai_compatible", {"model": "new-A"}),
                                    ("openai_compatible", {"distill_fallback_model": "new-B"}), ("rule_only", {})):
            with self.subTest(provider=provider, overrides=overrides):
                w.configure(distill={"provider": provider, "openai_compatible": {**opts, **overrides}})
                before = w.snapshot()
                self.assertEqual(dispatch(status_args, w.home, at)["model_fallbacks"], [])
                self.assertEqual(dispatch(brief_args, w.home, at)["model_fallbacks"], [])
                self.assertEqual(w.snapshot(), before)
                self.assertEqual(w.query("SELECT stage FROM model_fallbacks"), [("distill",)])
        w.call("compact", "--global")
        self.assertEqual(w.query("SELECT stage FROM model_fallbacks"), [])

    def test_brief_keeps_full_project_body_and_warning_with_oversized_model_labels(self):
        """
        极端长模型名不能挤掉 20,000 字节项目正文或换模提醒，状态仍返回模型全名。

        @return 无。
        """
        from easy_memory.briefs import collect_inputs

        w = self.ws
        cfg, con = self.memory(distill={"provider": "openai_compatible", "openai_compatible": {
            "distill_model": "测试首选" * 4000, "distill_fallback_model": "测试备选" * 4000}})
        pid = register_project(con, ProjectRef("manual", "size-fixture", "简报测试", w.project))
        project = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        body = {"position": "", "architecture": "现行架构", "deliverables": "近期产出", "open_items": "未完成"}
        body["position"] = "a" * (20000 - len(canonical_json(body).encode()))
        serialized = canonical_json(body)
        self.assertEqual(len(serialized.encode()), 20000)
        at = now_ms()
        with transaction(con):
            add_fact(con, cfg, project, Kind.RULE, "有效项目规则。", at)
            source_hash = collect_inputs(con, cfg, at)[pid].source_hash
            con.execute("INSERT INTO briefs(project_id,brief_json,source_hash,generated_at,provider,mode) "
                        "VALUES(?,?,?,?,'rule_only','local')", (pid, serialized, source_hash, at))
            BudgetManager(con, cfg).record_fallback("distill", "E_PROVIDER_HTTP", at)
        before = w.snapshot()
        data, raw = w.call("brief", "--project", project["project_key"])
        self.assertEqual(data["brief"], body)
        self.assertTrue(data["model_fallbacks_truncated"])
        self.assertIn("请更换首选模型", data["health_warning"]["message"])
        self.assertLessEqual(len(raw), 40000)
        self.assertTrue(raw.endswith(b"\n"))
        self.assertEqual(w.call("status")[0]["model_fallbacks"][0]["primary_model"], "测试首选" * 4000)
        self.assertEqual(w.snapshot(), before)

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
        self.assertLessEqual(len(stored.encode()), 20000)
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
        cfg, con = self.memory()
        at = now_ms() - 100
        pid = register_project(con, ProjectRef("manual", "project-budget", "合成容量工程", w.project))
        project = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        notes = [f"{i:02d}" + "录" * 398 + "。" for i in range(16)]
        for i, note in enumerate(notes):
            add_fact(con, cfg, project, Kind.NOTE, note, at - 20 + i)
        expected = {}
        for section, kind, char in (("position", Kind.NOTE, "位"), ("architecture", Kind.RULE, "规"),
                                    ("deliverables", Kind.INCIDENT, "交"), ("open_items", Kind.TASK, "待")):
            expected[section] = char * 399 + "。"
            add_fact(con, cfg, project, kind, expected[section], at)

        w.call("compact", "--force", "--cwd", str(w.project))
        brief = w.call("brief", "--cwd", str(w.project))[0]
        self.assertEqual(brief["active_facts"], 20)
        self.assertTrue(brief["limited"])
        positions = brief["brief"]["position"].splitlines()
        self.assertEqual(positions, [expected.pop("position"), *list(reversed(notes))[:12]])
        self.assertEqual({key: brief["brief"][key] for key in expected}, expected)
        (stored,), = w.query("SELECT brief_json FROM briefs WHERE project_id<>1")
        self.assertLessEqual(len(stored.encode()), 20000)
        self.assertGreater(len(stored.encode()), 19000)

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
        self.assertLessEqual(len(raw), 40000)
        self.assertTrue(brief["truncated"])
        self.assertEqual(brief["active_projects"], 60)
        for row in [*result["items"], *brief["projects"], *brief["brief"]["workstreams"]]:
            if row["project"] != "global":
                self.assertEqual(row["project_name"], names[row["project"]])
        self.assertEqual(len(brief["projects"]), 10)
