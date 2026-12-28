"""
检索实际索引、过滤顺序、同日邻域和最终 JSON 字节边界。

@since 2026-12-28
@author Easy Coding With Qoder
"""

from datetime import UTC, datetime

from easy_memory.database import transaction
from easy_memory.diagnostics import record_heartbeat
from easy_memory.distill import distill
from easy_memory.errors import EmemError
from easy_memory.facts import add_fact, correct_fact, register_project
from easy_memory.models import Kind, ProjectRef
from easy_memory.scan import scan
from easy_memory.search import search, show, timeline
from easy_memory.util import canonical_json, now_ms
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

    def test_default_three_summaries_and_nearest_timeline_items_fit_budget(self):
        """
        正常项目可返回三条短摘要；邻域不足时按锚点距离保留。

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
            self.assertEqual(set(item), {"public_id", "summary", "kind", "status", "time", "estimated_tokens", "project"})
            self.assertRegex(item["time"], r"^2026-01-01T00:00:\d{2}Z$")
        self.assertLessEqual({item["public_id"] for item in result["items"]}, set(ids))
        with transaction(con):
            narrow_ids = [add_fact(con, cfg, project, Kind.PREFERENCE, "复核" + word, AT + second * 1000)["public_id"]
                          for second, word in zip((21, 22, 25, 26, 32), "甲乙丙丁戊")]
            short_ids = [add_fact(con, cfg, project, Kind.NOTE, word, AT + second * 1000)["public_id"]
                         for second, word in zip((61, 62, 65, 66, 72), "ABCDE")]
        nearby = timeline(con, cfg, narrow_ids[2], now)
        self.assertTrue(nearby["truncated"])
        self.assertEqual(nearby["anchor"]["public_id"], narrow_ids[2])
        self.assertEqual([item["public_id"] for item in nearby["items"]], [narrow_ids[3]])
        chronological = timeline(con, cfg, short_ids[2], now)
        self.assertEqual([item["public_id"] for item in chronological["items"]], [short_ids[1], short_ids[3]])
        for output in (result, nearby, chronological):
            self.assertLessEqual(len((canonical_json(output) + "\n").encode()), 600)

    def test_three_short_results_fit_with_millisecond_times_and_standard_ids(self):
        """
        在本地和显式时区均保留三条标准 ID 摘要，含精度降档和转义边界。

        @return 无。
        """
        w = self.ws
        cfg, con = self.memory()
        kinds = (Kind.RULE, Kind.DECISION, Kind.PREFERENCE)
        occurrence = {}
        with transaction(con):
            pid = register_project(con, ProjectRef("manual", "fixture", "演示", w.project))
            project = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            for i in range(5):
                ms = AT + 52_321 + i * 1000
                for kind in kinds:
                    public_id = add_fact(con, cfg, project, kind, f"发布{i}", ms)["public_id"]
                    occurrence[public_id] = datetime.fromtimestamp(ms / 1000, UTC)
                add_fact(con, cfg, project, Kind.PREFERENCE, f'""复核{i}', ms)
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
                        self.assertLessEqual(len(raw), 600)
                        for item in result["items"]:
                            self.assertEqual(set(item), {"public_id", "summary", "kind", "status", "time", "estimated_tokens", "project"})
                            self.assertEqual((len(item["public_id"]), len(item["project"])), (34, 22))
                            self.assertEqual((item["kind"], item["status"], item["project"]),
                                             (kind, "active", project["project_key"]))
                            stamp = datetime.fromisoformat(item["time"])
                            self.assertIsNotNone(stamp.tzinfo)
                            loss = (occurrence[item["public_id"]] - stamp).total_seconds()
                            self.assertGreaterEqual(loss, 0)
                            self.assertLess(loss, 60 if len(item["time"]) == 14 else 1)
        escaped, raw = w.call("search", "复核", "--project", project["project_key"])
        self.assertEqual([item["time"] for item in escaped["items"]], ["20260101T0000Z"] * 3)
        self.assertLessEqual(len(raw), 600)

    def test_output_budgets_and_same_project_same_day_anchors(self):
        """
        历史锚点可看，查询不回填跨日跨项目结果；所有 JSON 含换行不超预算。

        @return 无。
        """
        cfg, con = self.memory()
        global_scope = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        with transaction(con):
            pid = register_project(con, ProjectRef("manual", "fixture", "演示", self.ws.project))
            project = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            anchor = add_fact(con, cfg, project, Kind.RULE, "初始版本", AT + 5)["public_id"]
            later = add_fact(con, cfg, project, Kind.RULE, "同日相邻", AT + 6)["public_id"]
            add_fact(con, cfg, project, Kind.RULE, "前一自然日", AT - 1)
            add_fact(con, cfg, global_scope, Kind.RULE, "其他项目", AT + 6)
            new = correct_fact(con, cfg, anchor, '"' * 320, AT + 7, expiry=AT + 30)["new_id"]
            follow = correct_fact(con, cfg, new, "再次替代", AT + 8)["new_id"]
            for n in range(10):
                add_fact(con, cfg, global_scope, Kind.RULE, "发布容量 " + "甲" * 95 + str(n), AT + 10 + n)
        detail = show(con, cfg, new, AT + 20)
        self.assertEqual(detail["body"], '"' * 320)
        self.assertEqual(detail["supersedes"], anchor)
        self.assertEqual(detail["superseded_by"], follow)
        self.assertEqual(detail["times"], {"ofr": "2026-01-01T00:00:00.007+00:00",
                                           "vt": "2026-01-01T00:00:00.008+00:00",
                                           "x": "2026-01-01T00:00:00.030+00:00"})
        self.assertEqual(set(detail["evidence"][0]), {"id", "source"})
        self.assertEqual(detail["evidence"][0]["source"], "manual")
        nearby = timeline(con, cfg, later, AT + 20)
        self.assertEqual(nearby["anchor"]["public_id"], later)
        self.assertEqual([r["public_id"] for r in nearby["items"]], [follow])
        query = search(con, cfg, "发布", AT + 20, limit=20)
        self.assertTrue(query["truncated"])
        self.assertEqual(query["health_warning"]["code"], "never_synced")
        for result, budget in ((detail, 1200), (nearby, 600), (query, 600)):
            self.assertLessEqual(len((canonical_json(result) + "\n").encode()), budget)

    def test_long_evidence_is_paged_without_loss(self):
        """
        分段保留超长证据定位，正文和事实 ID 每页都完整。

        @return 无。
        """
        cfg, con = self.memory()
        thread = "thread-length-" + '"' * 440 + "甲" * 85
        source = self.source()
        source.thread(thread)
        now = AT + 1_300_000
        scan(con, cfg, now)
        scan(con, cfg, now + 1)
        self.assertEqual(distill(con, cfg, now + 2)["facts_created"], 1)
        public_id = con.execute("SELECT public_id FROM facts").fetchone()[0]
        chunks = []
        for page in range(1, 40):
            detail = show(con, cfg, public_id, now + 3, evidence_page=page)
            self.assertEqual(detail["body"], "发布前必须保留检查记录")
            self.assertLessEqual(len((canonical_json(detail) + "\n").encode()), 1200)
            locator = detail["evidence"][0]
            if locator.get("field") == "thread_id":
                chunks.append(locator["fragment"])
            if not detail["more_evidence"]:
                break
        else:
            self.fail("证据分页未终止")
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), thread)
