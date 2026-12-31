"""
检索实际索引、过滤顺序、同日邻域和最终 JSON 字节边界。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
from datetime import UTC, datetime

from easy_memory.database import transaction
from easy_memory.diagnostics import record_heartbeat
from easy_memory.distill import distill
from easy_memory.errors import EmemError
from easy_memory.facts import add_fact, correct_fact, register_project
from easy_memory.models import Kind, ProjectRef
from easy_memory.scan import scan
from easy_memory.search import recent, search, timeline
from easy_memory.util import DAY_MS, canonical_json, now_ms
from tests.fixtures.http_stub import HTTPStub, SUCCESS
from tests.support import AT, IsolatedTest


class SearchTest(IsolatedTest):

    """
    用不同项目与日期构造确定的检索预期和极端序列化输入。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def test_cjk_short_words_symbols_scopes_and_stability(self):
        """
        两路 FTS、短词和实体可搜索，显式项目与黑名单不能越界。

        @return 无。
        """
        cfg, con = self.memory()
        con.execute("INSERT INTO projects VALUES(8,'p_fixture','manual','fixture','演示',?,1)", (str(self.ws.project),))
        project = con.execute("SELECT * FROM projects WHERE id=8").fetchone()
        global_scope = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        with transaction(con):
            item = add_fact(con, cfg, project, Kind.RULE, '发布检查使用 release.flag 和 "OR" 加 * 字面量', AT)["public_id"]
            other = add_fact(con, cfg, global_scope, Kind.RULE, "发布检查使用备用方案", AT + 1)["public_id"]
            expired = add_fact(con, cfg, project, Kind.NOTE, "发布检查的过期摘要", AT, AT + 2)["public_id"]
        for term in ("发布", "发布检查", "发", "RELEASE.FLAG", '"OR"', "和 \"OR\" 加 *"):
            with self.subTest(query=term):
                reply = search(con, cfg, term, AT + 10, cwd=self.ws.project)
                self.assertEqual([row["public_id"] for row in reply["items"]], [item])
        result = search(con, cfg, "发布", AT + 10)
        actual = [r["public_id"] for r in result["items"]]
        self.assertCountEqual(actual, [item, other])
        self.assertNotIn(expired, actual)
        self.assertEqual(search(con, cfg, "发布", AT + 10), result)
        self.assertEqual(search(con, cfg, "发布", AT + 10, kind=Kind.NOTE)["items"], [])
        self.assertEqual(search(con, cfg, "发布", AT + 10, since=AT + 2)["items"], [])
        with self.assertRaises(EmemError) as missing:
            search(con, cfg, "发布", AT + 10, project="other")
        self.assertEqual(missing.exception.code, "E_NOT_FOUND")
        excluded = self.ws.configure(source={"ignore_projects": ["id:fixture"]})
        self.assertEqual([r["public_id"] for r in search(con, excluded, "发布", AT + 10)["items"]], [other])

    def test_v031_ac14_new_facts_outlive_legacy_ttl_and_explicit_expiry_still_wins(self):
        """
        模拟历史积压，核对自动与人工新事实持续可搜及显式到期清索引。

        @return 无。
        """
        from easy_memory.facts import expire_facts, insert_candidates
        from easy_memory.models import CandidateFact, Evidence

        cfg, con = self.memory()
        source = self.source()
        source.thread(text="可检索合成证据。")
        now = AT + 120 * DAY_MS
        scan(con, cfg, now)
        scan(con, cfg, now + 1)
        jid, pid = con.execute("SELECT j.id,s.project_id FROM distill_jobs j JOIN sessions s ON j.session_id=s.id").fetchone()
        project = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        event, excerpt = con.execute("SELECT id,excerpt FROM source_events WHERE role='user'").fetchone()
        with transaction(con):
            old = add_fact(con, cfg, project, Kind.NOTE, "长期索引 historical", AT, AT + 7 * DAY_MS)["public_id"]
            for kind in (Kind.NOTE, Kind.INCIDENT, Kind.TASK):
                add_fact(con, cfg, project, kind, f"长期索引 manual {kind}", AT)
                candidate_fact = CandidateFact(kind, f"长期索引 collected {kind}", (Evidence("e1", "user", excerpt, event),))
                self.assertEqual(insert_candidates(con, cfg, pid, jid, (candidate_fact,), "rule_only", now), 1)
            self.assertEqual(expire_facts(con, now + DAY_MS), 0)
        result = search(con, cfg, "长期索引", now + DAY_MS, limit=10)
        self.assertEqual(len(result["items"]), 6)
        self.assertNotIn(old, [item["public_id"] for item in result["items"]])
        self.assertEqual(self.ws.query("SELECT status,count(*) FROM facts GROUP BY status ORDER BY status"),
                         [("active", 6), ("expired", 1)])
        for table in ("facts_fts", "facts_cjk_fts"):
            self.assertEqual(self.ws.query(f"SELECT count(*) FROM {table} WHERE rowid IN (SELECT id FROM facts WHERE expires_at IS NOT NULL)"), [(0,)])

    def test_freshness_breaks_near_matches_without_overpowering_strong_literals(self):
        """
        用真实短词位置及 90 天跨度区分新旧权重，同时保留强命中的优先级。

        @return 无。
        """
        cfg, con = self.memory()
        project = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        at = AT + 90 * DAY_MS
        with transaction(con):
            strongest = add_fact(con, cfg, project, Kind.RULE, "核验旧流程", AT)["public_id"]
            old = add_fact(con, cfg, project, Kind.RULE, "复核旧流程", AT)["public_id"]
            filler = add_fact(con, cfg, project, Kind.RULE, "持续核验", AT)["public_id"]
            new = add_fact(con, cfg, project, Kind.RULE, "现流程核验", at)["public_id"]
        self.assertEqual(con.execute("SELECT instr(body,'核') FROM facts ORDER BY id").fetchall()[3][0], 4)
        result = search(con, cfg, "核", at, project="global", limit=4)
        self.assertEqual([row["public_id"] for row in result["items"]], [strongest, new, old, filler])

    def test_mixed_query_requires_english_and_symbols_literally(self):
        """
        中文二元词不能绕过英文、引号或类似查询运算符的条件。

        @return 无。
        """
        cfg, con = self.memory()
        project = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        terms = ('发布 "OR"', '发布 -other', '发布 NOT', '发布"foo"', '发布 release.flag')
        with transaction(con):
            for suffix in ("检查", " or", " other", " foo"):
                add_fact(con, cfg, project, Kind.NOTE, "发布" + suffix, AT)
            add_fact(con, cfg, project, Kind.NOTE, "NOT 发布", AT)
            flag = add_fact(con, cfg, project, Kind.NOTE, "release.flag 发布", AT)["public_id"]
        for term in terms:
            with self.subTest(term=term):
                self.assertEqual(search(con, cfg, term, AT + 1)["items"], [])
        self.assertEqual([r["public_id"] for r in search(con, cfg, "release.flag", AT + 1)["items"]], [flag])
        with transaction(con):
            matched = {term: add_fact(con, cfg, project, Kind.NOTE, term, AT)["public_id"] for term in terms}
        for term, public_id in matched.items():
            with self.subTest(term=term):
                self.assertEqual([row["public_id"] for row in search(con, cfg, term, AT + 1)["items"]], [public_id])
        self.assertEqual(search(con, cfg, "发布　ＮＯＴ", AT + 1)["items"][0]["public_id"], matched["发布 NOT"])

    def test_mixed_body_filter_runs_before_both_candidate_limits(self):
        """
        即便高名次索引假命中超出上限，实际含有混合字面量的长正文仍可召回。

        @return 无。
        """
        cfg, con = self.memory()
        project = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        with transaction(con):
            for n in range(105):
                add_fact(con, cfg, project, Kind.NOTE, f"NOT {n} 发布", AT)
            body = "发布 NOT " + "长条目需要保留完整内容。" * 5
            exact = add_fact(con, cfg, project, Kind.NOTE, body, AT)["public_id"]
        self.assertEqual(con.execute("SELECT count(*) FROM facts_fts WHERE facts_fts MATCH ?",
                                     ('"发布 not"',)).fetchone()[0], 106)
        self.assertEqual(con.execute("SELECT count(*) FROM facts_cjk_fts WHERE facts_cjk_fts MATCH '发布'").fetchone()[0], 106)
        result = search(con, cfg, "发布 NOT", AT + 1)
        self.assertEqual([row["public_id"] for row in result["items"]], [exact])
        self.assertNotIn("truncated", result)

    def test_english_literal_checks_body_before_candidate_limit(self):
        """
        索引拼接的反序假命中不能挤掉真实长正文，精确实体仍可独立匹配。

        @return 无。
        """
        cfg, con = self.memory()
        project = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        count_sql = "SELECT count(*) FROM facts_fts WHERE facts_fts MATCH ?"
        for query, first, last in (("release.flag NOT", "NOT", "release.flag"),
                                   ("bar.flag foo.flag", "foo.flag", "bar.flag")):
            with self.subTest(query=query):
                expression = '"' + query.lower() + '"'
                with transaction(con):
                    for n in range(105):
                        add_fact(con, cfg, project, Kind.NOTE, f"{first} {n} {last}", AT)
                    body = query + " " + "长条目需要保留完整内容。" * 5
                    exact = add_fact(con, cfg, project, Kind.NOTE, body, AT)["public_id"]
                self.assertEqual(con.execute(count_sql, (expression,)).fetchone()[0], 106)
                self.assertIsNone(con.execute("""
                    SELECT 1 FROM (SELECT rowid FROM facts_fts WHERE facts_fts MATCH ? ORDER BY rank,rowid LIMIT 100)
                    WHERE rowid=(SELECT id FROM facts WHERE public_id=?)
                    """, (expression, exact)).fetchone())
                result = search(con, cfg, query, AT + 1)
                self.assertEqual([item["public_id"] for item in result["items"]], [exact])
                self.assertNotIn("truncated", result)
        with transaction(con):
            entity = add_fact(con, cfg, project, Kind.NOTE, "启用 release.flag", AT + 2)["public_id"]
            # 此次测试只让精确实体表命中，以区分两条真实查询路径。
            con.execute("DELETE FROM facts_fts WHERE facts_fts MATCH ?", ('"release.flag"',))
        result = search(con, cfg, "release.flag", AT + 3, since=AT + 2)
        self.assertEqual([item["public_id"] for item in result["items"]], [entity])

    def test_equal_bm25_keeps_manual_facts_before_and_at_candidate_limit(self):
        """
        中文索引的五条同分事实和 trigram 的百条截断都应优先人工事实。

        @return 无。
        """
        cfg, con = self.memory()
        project = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        for query, table, count in (("收款", "facts_cjk_fts", 4), ("verify receipt", "facts_fts", 100)):
            with self.subTest(table=table, rule_only=count):
                with transaction(con):
                    rules = [add_fact(con, cfg, project, Kind.RULE, f"{query} {i:03d}", AT)["public_id"]
                             for i in range(count)]
                    con.executemany("UPDATE facts SET origin='rule_only' WHERE public_id=?", ((key,) for key in rules))
                    manual = add_fact(con, cfg, project, Kind.RULE, f"{query} {count:03d}", AT)["public_id"]
                ranks = con.execute(f"SELECT rank FROM {table} WHERE {table} MATCH ?", (f'"{query}"',)).fetchall()
                self.assertEqual(len(ranks), count + 1)
                self.assertEqual(len({row[0] for row in ranks}), 1)
                reply, _ = self.ws.call("search", query, "-k", "1")
                self.assertEqual([item["public_id"] for item in reply["items"]], [manual])
                self.assertTrue(reply["truncated"])

    def test_equal_lexical_score_leaves_implicit_project_preference_intact(self):
        """
        同分、同来源且同一时点的条目不因入库顺序压过隐式当前项目加分。

        @return 无。
        """
        cfg, con = self.memory()
        with transaction(con):
            pid = register_project(con, ProjectRef("manual", "current", "当前工程", self.ws.root))
            current = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            other = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
            ids = [add_fact(con, cfg, project, Kind.RULE, f"账链对齐{i}", AT)["public_id"]
                   for i, project in enumerate((other, current, other))]
        output, _ = self.ws.call("search", "账链对齐", "-k", "1")
        self.assertEqual([item["public_id"] for item in output["items"]], [ids[1]])

    def test_short_literal_and_entity_candidate_limits_keep_manual_facts(self):
        """
        同位置的单字命中和纯精确实体也按质量打破候选上限的平局。

        @return 无。
        """
        cfg, con = self.memory()
        project = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        for term in ("核", "ledger.flag"):
            with self.subTest(term=term):
                with transaction(con):
                    for i in range(100):
                        add_fact(con, cfg, project, Kind.RULE, f"{term} {i:03d}", AT)
                    con.execute("UPDATE facts SET origin='rule_only' WHERE instr(body,?)=1", (term,))
                    manual = add_fact(con, cfg, project, Kind.RULE, f"{term} 100", AT)["public_id"]
                    if term == "ledger.flag":
                        con.execute("DELETE FROM facts_fts WHERE facts_fts MATCH ?", ('"ledger.flag"',))
                reply, _ = self.ws.call("search", term, "-k", "1")
                self.assertEqual([item["public_id"] for item in reply["items"]], [manual])
                self.assertTrue(reply["truncated"])

    def test_cjk_grams_are_not_a_match_without_the_literal_phrase(self):
        """
        中文二元词即使全部存在，也不能跨片段拼成正文没有的短语。

        @return 无。
        """
        cfg, con = self.memory()
        project = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        with transaction(con):
            add_fact(con, cfg, project, Kind.NOTE, "发布计划,布检查验", AT)
            exact = add_fact(con, cfg, project, Kind.NOTE, "发布检查", AT)["public_id"]
        count = con.execute("SELECT count(*) FROM facts_cjk_fts WHERE facts_cjk_fts MATCH ?",
                            ('"发布" AND "布检" AND "检查"',)).fetchone()[0]
        self.assertEqual(count, 2)
        result = search(con, cfg, "发布检查", AT + 1)
        self.assertEqual([item["public_id"] for item in result["items"]], [exact])

    def test_default_search_and_timeline_yield_full_summaries(self):
        """
        默认返回三条检索摘要及锚点前后各两条，正常输出不裁剪。

        @return 无。
        """
        cfg, con = self.memory()
        now = AT + 120_000
        record_heartbeat(cfg, sync_at=now)
        with transaction(con):
            pid = register_project(con, ProjectRef("manual", "fixture", "演示", self.ws.project))
            project = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            ids = [add_fact(con, cfg, project, Kind.NOTE, "发布" + word, AT + second * 1000)["public_id"]
                   for second, word in zip((1, 2, 5, 6, 12), "甲乙丙丁戊")]
        result = search(con, cfg, "发布", now, project=project["project_key"])
        self.assertEqual(len(result["items"]), 3)
        self.assertNotIn("health_warning", result)
        for item in result["items"]:
            self.assertEqual(item["project_name"], "演示")
            self.assertIn(item["summary"], {"发布" + word for word in "甲乙丙丁戊"})
            self.assertEqual(datetime.fromisoformat(item["time"]).date(), datetime(2026, 1, 1).date())
        self.assertLessEqual({item["public_id"] for item in result["items"]}, set(ids))
        with transaction(con):
            narrow_ids = [add_fact(con, cfg, project, Kind.PREFERENCE, "复核" + word, AT + second * 1000)["public_id"]
                          for second, word in zip((21, 22, 25, 26, 32), "甲乙丙丁戊")]
            short_ids = [add_fact(con, cfg, project, Kind.NOTE, word, AT + second * 1000)["public_id"]
                         for second, word in zip((61, 62, 65, 66, 72), "ABCDE")]
        nearby = timeline(con, cfg, narrow_ids[2], now)
        self.assertNotIn("truncated", nearby)
        self.assertEqual(nearby["anchor"]["public_id"], narrow_ids[2])
        self.assertEqual([item["public_id"] for item in nearby["items"]], narrow_ids[:2] + narrow_ids[3:])
        chronological = timeline(con, cfg, short_ids[2], now)
        self.assertEqual([item["public_id"] for item in chronological["items"]], short_ids[:2] + short_ids[3:])
        for item in [chronological["anchor"], *chronological["items"]]:
            self.assertEqual((item["project_name"], item["status"]), ("演示", "active"))
        for output in (result, nearby, chronological):
            self.assertLessEqual(len((canonical_json(output) + "\n").encode()), 8000)

    def test_three_short_results_keep_millisecond_times_and_full_metadata(self):
        """
        在本地和显式时区均保留三条完整 ID、毫秒精度及元数据。

        @return 无。
        """
        w = self.ws
        cfg, con = self.memory()
        kinds = (Kind.RULE, Kind.DECISION, Kind.PREFERENCE)
        occurrence, quoted = {}, {}
        with transaction(con):
            pid = register_project(con, ProjectRef("manual", "fixture", "演示", w.project))
            project = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            for i in range(5):
                ms = AT + 52_321 + i * 1000
                for kind in kinds:
                    public_id = add_fact(con, cfg, project, kind, f"发布{i}", ms)["public_id"]
                    occurrence[public_id] = datetime.fromtimestamp(ms / 1000, UTC)
                public_id = add_fact(con, cfg, project, Kind.PREFERENCE, f'""复核{i}', ms)["public_id"]
                quoted[public_id] = datetime.fromtimestamp(ms / 1000, UTC)
        record_heartbeat(cfg, sync_at=now_ms())
        for zone in ("local", "Asia/Shanghai", "UTC"):
            w.configure(general={"timezone": zone})
            for kind in kinds:
                for count, since in ((3, ("--since", "2026-01-01T00:00:54Z")), (5, ())):
                    with self.subTest(zone=zone, kind=kind, candidates=count):
                        result, raw = w.call("search", "发布", "--project", project["project_key"],
                                             "--kind", kind, *since, env={"TZ": "Asia/Shanghai"})
                        self.assertEqual(len(result["items"]), 3)
                        self.assertEqual("truncated" in result, count > 3)
                        self.assertNotIn("health_warning", result)
                        self.assertTrue(raw.endswith(b"\n"))
                        self.assertLessEqual(len(raw), 8000)
                        for item in result["items"]:
                            self.assertEqual(set(item), {"public_id", "summary", "kind", "time", "project", "project_name",
                                                         "status", "estimated_tokens"})
                            self.assertEqual((len(item["public_id"]), len(item["project"])), (34, 22))
                            self.assertEqual((item["kind"], item["status"], item["project"], item["project_name"]),
                                             (kind, "active", project["project_key"], "演示"))
                            self.assertEqual(item["estimated_tokens"], 3)
                            self.assertTrue(item["time"].endswith(".321" + ("+00:00" if zone == "UTC" else "+08:00")))
                            self.assertEqual(datetime.fromisoformat(item["time"]), occurrence[item["public_id"]])
        escaped, raw = w.call("search", "复核", "--project", project["project_key"])
        self.assertEqual(len(escaped["items"]), 3)
        for item in escaped["items"]:
            self.assertEqual(datetime.fromisoformat(item["time"]), quoted[item["public_id"]])
            self.assertTrue(item["summary"].startswith('""复核'))
            self.assertEqual(item["project_name"], "演示")
        self.assertLessEqual(len(raw), 8000)

    def test_search_and_recent_prioritize_manual_and_distilled_facts(self):
        """
        大量字面命中的本地摘录不挤掉人工和外部决策；近期榜仍优先真正较新的证据。

        @return 无。
        """
        cfg, con = self.memory()
        fixture = self.source()
        for i in range(6):
            fixture.thread(f"draft-{i}", at=AT + 1000 + i, text=f"必须检查架构{i}")
        latest_text = "必须检查架构最新一项"
        fixture.thread("more-recent", at=AT + 3_700_000, text=latest_text)
        now = AT + 5_200_000
        scan(con, cfg, now)
        self.assertEqual(scan(con, cfg, now + 1)["queued"], 7)
        self.assertEqual(distill(con, cfg, now + 2, clock=lambda: now + 2)["facts_created"], 7)
        project = con.execute("SELECT * FROM projects WHERE source='t3_sqlite'").fetchone()
        with transaction(con):
            manual = add_fact(con, cfg, project, Kind.DECISION,
                              "架构采用事件流记录写入，读模型只通过独立订阅更新，不共享可变状态。", AT)["public_id"]
        with HTTPStub() as server:
            cfg = self.ws.configure(distill={"provider": "openai_compatible",
                                             "openai_compatible": {"model": "fixture", "base_url": server.base}})
            candidate = "架构确定由主库写入事件并异步驱动读侧，避免同步双写。"
            fixture.thread("distilled", at=AT + 3, text=candidate)
            response = json.loads(SUCCESS)
            response["choices"][0]["message"]["content"] = json.dumps({"facts": [
                {"kind": "decision", "text": candidate, "evidence_ids": ["e1"]},
            ]})
            server.body = json.dumps(response).encode()
            scan(con, cfg, now + 3)
            self.assertEqual(scan(con, cfg, now + 4)["queued"], 1)
            result = distill(con, cfg, now + 5, clock=lambda: now + 5)
            self.assertEqual((result["provider_calls"], result["facts_created"]), (1, 1))
        external, = self.ws.query("SELECT public_id FROM facts WHERE origin='openai_compatible'")[0]
        latest, = self.ws.query("SELECT public_id FROM facts WHERE body=?", (latest_text,))[0]
        record_heartbeat(cfg, sync_at=now + 5)
        matches = search(con, cfg, "架构", now + 6, project=project["project_key"])["items"]
        self.assertEqual(len(matches), 3)
        self.assertLessEqual({manual, external}, {item["public_id"] for item in matches})
        newest = recent(con, cfg, now + 6, project=project["project_key"], limit=3)
        self.assertEqual([(r["public_id"], r["origin"]) for r in newest["items"]],
                         [(latest, "rule_only"), (external, "openai_compatible"), (manual, "manual")])
        self.assertTrue(newest["truncated"])

    def test_search_timeline_and_recent_return_ten_complete_work_facts(self):
        """
        十条较长中文事实在常见查询中原样保留，项目名和全部元数据齐全。

        @return 无。
        """
        cfg, con = self.memory(general={"timezone": "Asia/Shanghai"})
        label = "演示发布平台"
        with transaction(con):
            pid = register_project(con, ProjectRef("manual", "readable", label, self.ws.project))
            project = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            bodies = [f"归档流程第 {i} 项核对 LedgerWriter 组件，" + "保留审批记录并对账。" * 15 for i in range(10)]
            expected = {add_fact(con, cfg, project, Kind.RULE, body, AT + i + 1)["public_id"]: body
                        for i, body in enumerate(bodies)}
        record_heartbeat(cfg, sync_at=now_ms())
        ids = list(expected)
        cases = (("search", "归档流程", "-k", "10"), ("timeline", ids[5], "--around", "5"), ("recent",))
        for args in cases:
            with self.subTest(command=args[0]):
                result, raw = self.ws.call(*args)
                self.assertTrue(raw.endswith(b"\n"))
                self.assertGreater(len(raw), 6000)
                self.assertLessEqual(len(raw), 12000 if args[0] == "recent" else 8000)
                self.assertNotIn("truncated", result)
                items = result["items"]
                if args[0] == "timeline":
                    self.assertEqual([item["public_id"] for item in items], ids[:5] + ids[6:])
                    items = [*items, result["anchor"]]
                self.assertCountEqual([item["public_id"] for item in items], ids)
                for item in items:
                    self.assertEqual((item["project_name"], item["status"], item["summary"]),
                                     (label, "active", expected[item["public_id"]]))
                    self.assertGreater(item["estimated_tokens"], 100)
                    self.assertTrue(item["time"].endswith("+08:00"))

    def test_summary_budgets_clip_or_drop_only_the_lowest_priority_rows(self):
        """
        近上限正文含四字节字符与转义，越界时保住基础字段及可读摘要。

        @return 无。
        """
        cfg, con = self.memory(general={"timezone": "Asia/Shanghai"})
        label = "\U00020000" + '"' * 112 + "团队" * 23
        prefix = "\U00020001发布标志"
        bodies = [prefix + f"{i:02d}" + ('"\\\U00020000' * 129) for i in range(19)]
        with transaction(con):
            pid = register_project(con, ProjectRef("manual", "unicode", label, self.ws.project))
            project = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            ids = [add_fact(con, cfg, project, Kind.RULE, body, AT + i)["public_id"] for i, body in enumerate(bodies)]
        expected = dict(zip(ids, bodies))
        times = {public_id: f"2026-01-01T08:00:00.{i:03d}+08:00" for i, public_id in enumerate(ids)}
        newest = ids[::-1]
        nearest = [ids[i] for offset in range(1, 10) for i in (9 - offset, 9 + offset)]
        cases = ((("search", "发布标志", "-k", "20"), 8000, newest),
                 (("timeline", ids[9], "--around", "10"), 8000, nearest),
                 (("recent", "-k", "20"), 12000, newest))
        clipped = []
        for args, budget, priority in cases:
            with self.subTest(command=args[0]):
                result, raw = self.ws.call(*args)
                self.assertTrue(raw.endswith(b"\n"))
                self.assertLessEqual(len(raw), budget)
                self.assertTrue(result["truncated"])
                items = result["items"]
                self.assertGreaterEqual(len(items), 3)
                self.assertLess(len(items), len(priority))
                kept = priority[:len(items)]
                actual = [item["public_id"] for item in items]
                if args[0] == "timeline":
                    self.assertEqual(actual, [public_id for public_id in ids if public_id in kept])
                    anchor = result["anchor"]
                    self.assertEqual((anchor["public_id"], anchor["summary"]), (ids[9], bodies[9]))
                    items = [anchor, *items]
                else:
                    self.assertEqual(result["health_warning"]["code"], "never_synced")
                    self.assertEqual(actual, kept)
                for item in items:
                    public_id = item["public_id"]
                    self.assertEqual((item["project"], item["project_name"], item["kind"], item["status"], item["time"]),
                                     (project["project_key"], label, "rule", "active", times[public_id]))
                    self.assertGreater(item["estimated_tokens"], 0)
                    if args[0] == "recent":
                        self.assertEqual(item["origin"], "manual")
                    summary = item["summary"]
                    if summary != expected[public_id]:
                        self.assertEqual(public_id, kept[-1])
                        self.assertTrue(summary.startswith(prefix) and summary.endswith("…"))
                        self.assertTrue(expected[public_id].startswith(summary[:-1]))
                        clipped.append(args[0])
        self.assertGreater(len(clipped), 0)
        self.assertLess(len(clipped), len(cases))

    def test_history_keeps_complete_versions_and_same_project_same_day_anchors(self):
        """
        历史版本的正文、时间轴和定位同页，邻域不回填跨日或跨项目结果。

        @return 无。
        """
        cfg, con = self.memory()
        label = "\U00020000演示平台" + '"' * 180 + "甲" * 16
        body = '"' * 800
        global_scope = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        with transaction(con):
            pid = register_project(con, ProjectRef("manual", "fixture", label, self.ws.project))
            project = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            first = add_fact(con, cfg, project, Kind.RULE, "初始版本", AT + 5)["public_id"]
            later = add_fact(con, cfg, project, Kind.RULE, "同日相邻", AT + 6)["public_id"]
            add_fact(con, cfg, project, Kind.RULE, "前一自然日", AT - 1)
            add_fact(con, cfg, global_scope, Kind.RULE, "其他项目", AT + 6)
            new = correct_fact(con, cfg, first, body, AT + 7, expiry=AT + 30)["new_id"]
            follow = correct_fact(con, cfg, new, "再次替代", AT + 8)["new_id"]
        detail, raw = self.ws.call("show", new)
        self.assertTrue(raw.endswith(b"\n"))
        self.assertLessEqual(len(raw), 16000)
        self.assertEqual((detail["public_id"], detail["project_name"], detail["body"], detail["status"]),
                         (new, label, body, "superseded"))
        self.assertEqual(detail["version_chain"], [first, new, follow])
        self.assertEqual((detail["supersedes"], detail["superseded_by"]), (first, follow))
        for fields, timestamp in ((('occurred_at', 'valid_from', 'recorded_at'), "2026-01-01T00:00:00.007+00:00"),
                                  (('valid_to', 'retired_at'), "2026-01-01T00:00:00.008+00:00"),
                                  (('expires_at',), "2026-01-01T00:00:00.030+00:00")):
            for field in fields:
                self.assertEqual(detail[field], timestamp)
        self.assertEqual((detail["more_versions"], detail["more_evidence"], detail["evidence_count"]), (False, False, 1))
        evidence, = detail["evidence"]
        self.assertEqual(set(evidence), {"id", "source"})
        self.assertEqual(evidence["source"], "manual")
        current, raw = self.ws.call("timeline", later, "--around", "10")
        self.assertLessEqual(len(raw), 8000)
        self.assertEqual(current["anchor"]["public_id"], later)
        self.assertEqual([r["public_id"] for r in current["items"]], [follow])
        historical, raw = self.ws.call("timeline", new, "--around", "10")
        self.assertLessEqual(len(raw), 8000)
        self.assertEqual((historical["anchor"]["public_id"], historical["anchor"]["status"]), (new, "superseded"))
        self.assertEqual([r["public_id"] for r in historical["items"]], [first, later, follow])

    def test_long_evidence_is_paged_without_loss(self):
        """
        普通定位同页返回；超长定位按同一证据的字段与片号无损重组。

        @return 无。
        """
        cfg, con = self.memory()
        label = "\U00020000" + "团队" * 40
        prefix = "必须核对版本 "
        body = prefix + '"' * (800 - len(prefix.encode()))
        thread = "thread-length-" + ('"\\\U00020000' * 2100)
        source = self.source()
        source.add_project("mixed-locators", self.ws.project, label)
        source.thread("short-thread", project="mixed-locators", text=body)
        source.thread(thread, at=AT + 1, project="mixed-locators", text=body)
        with transaction(con):
            pid = register_project(con, ProjectRef("t3_sqlite", "mixed-locators", label, self.ws.project))
            project = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            public_id = add_fact(con, cfg, project, Kind.RULE, body, AT)["public_id"]
        now = AT + 1_300_000
        scan(con, cfg, now)
        self.assertEqual(scan(con, cfg, now + 1)["queued"], 2)
        self.assertEqual(distill(con, cfg, now + 2)["facts_created"], 0)
        entries = []
        for page in range(1, 10):
            detail, raw = self.ws.call("show", public_id, "--evidence-page", str(page))
            self.assertTrue(raw.endswith(b"\n"))
            self.assertLessEqual(len(raw), 16000)
            self.assertEqual((detail["public_id"], detail["body"], detail["project_name"], detail["occurred_at"]),
                             (public_id, body, label, "2026-01-01T00:00:00.000+00:00"))
            self.assertEqual(detail["evidence_count"], 3)
            self.assertEqual(detail["version_chain"], [public_id] if page == 1 else [])
            self.assertFalse(detail["more_versions"])
            if page == 1:
                self.assertTrue(detail["more_evidence"])
                manual, short = detail["evidence"][:2]
                self.assertEqual((set(manual), manual["source"]), ({"id", "source"}, "manual"))
                self.assertEqual(short, {"id": short["id"], "source": "t3_sqlite", "role": "user", "available": True,
                                         "thread_id": "short-thread", "run_id": "short-thread:run",
                                         "message_id": "short-thread:user"})
            entries.extend(detail["evidence"])
            if not detail["more_evidence"]:
                break
        else:
            self.fail("证据分页未终止")
        fragments = entries[2:]
        self.assertEqual(len({entry["id"] for entry in fragments}), 1)
        self.assertNotIn(fragments[0]["id"], [manual["id"], short["id"]])
        expected = {"thread_id": thread, "run_id": thread + ":run", "message_id": thread + ":user"}
        self.assertEqual({entry["field"] for entry in fragments}, expected.keys())
        for field, value in expected.items():
            parts = [entry for entry in fragments if entry["field"] == field]
            self.assertGreater(len(parts), 1)
            self.assertEqual([entry["part"] for entry in parts], list(range(1, len(parts) + 1)))
            for entry in parts:
                self.assertEqual((entry["source"], entry["role"], entry["available"], entry["parts"]),
                                 ("t3_sqlite", "user", True, len(parts)))
                self.assertNotIn("excerpt", entry)
            self.assertEqual("".join(entry["fragment"] for entry in parts), value)

    def test_long_version_chain_pages_preserve_order_and_full_public_ids(self):
        """
        版本链超过单页时，按原序续读；正文和相邻版本指针保持完整。

        @return 无。
        """
        cfg, con = self.memory()
        project = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        with transaction(con):
            versions = [add_fact(con, cfg, project, Kind.RULE, "版本 0", AT)["public_id"]]
            for i in range(1, 470):
                versions.append(correct_fact(con, cfg, versions[-1], f"版本 {i}", AT + i)["new_id"])
        first, raw_first = self.ws.call("show", versions[250])
        last, raw_last = self.ws.call("show", versions[250], "--evidence-page", "2")
        for page, raw in ((first, raw_first), (last, raw_last)):
            self.assertTrue(raw.endswith(b"\n"))
            self.assertLessEqual(len(raw), 16000)
            self.assertEqual((page["public_id"], page["body"], page["status"]), (versions[250], "版本 250", "superseded"))
            self.assertEqual((page["supersedes"], page["superseded_by"]), (versions[249], versions[251]))
        self.assertTrue(first["more_versions"] and first["more_evidence"])
        self.assertFalse(last["more_versions"] or last["more_evidence"])
        self.assertTrue(first["version_chain"] and last["version_chain"])
        self.assertEqual(first["version_chain"] + last["version_chain"], versions)
        self.assertEqual(first["evidence"], [])
        self.assertEqual([entry["source"] for entry in last["evidence"]], ["manual"])
