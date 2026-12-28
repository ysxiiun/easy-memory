"""
以可控时钟和伪 T3 数据验证扫描事务、游标及证据撤回。

@since 2026-12-28
@author Easy Coding With Qoder
"""

from unittest.mock import patch

from easy_memory.distill import distill
from easy_memory.errors import EmemError
from easy_memory.scan import scan
from easy_memory.sources.t3_sqlite import T3SQLiteAdapter
from tests.support import AT, IsolatedTest, t3_time


class FakeClock:

    """
    只给测试控制观察时点，不替换生产稳定判定。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def __init__(self, value: int):
        """
        从固定 UTC 毫秒开始。

        @param value 初始时刻。
        @return 无。
        """
        self.value = value

    def move(self, milliseconds: int) -> int:
        """
        将时间推进指定毫秒数并返回当前值。

        @param milliseconds 非负偏移。
        @return 新的 UTC 毫秒。
        """
        self.value += milliseconds
        return self.value


class ScanTest(IsolatedTest):

    """
    核验重复、编辑、推迟、故障和黑名单下的可观察写入。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def test_idle_boundary_two_independent_observations_and_dry_run(self):
        """
        1,199 秒或同一时刻重复不入队；1,200 秒时提交且不重复。

        @return 无。
        """
        config, con = self.memory()
        self.source().thread()
        clock = FakeClock(AT + 1_199_000)
        self.assertEqual(scan(con, config, clock.value)["queued"], 0)
        self.assertEqual(scan(con, config, clock.value)["queued"], 0)
        baseline = self.ws.snapshot()
        self.assertEqual(scan(con, config, clock.move(1000), dry_run=True)["queued"], 1)
        self.assertEqual(self.ws.snapshot(), baseline)
        self.assertEqual(scan(con, config, clock.value)["queued"], 1)
        self.assertEqual(scan(con, config, clock.move(1))["queued"], 0)
        self.assertEqual(self.ws.query("SELECT count(*) FROM distill_jobs"), [(1,)])

    def test_distill_uses_newest_evidence_before_enqueue_time_with_id_tiebreak(self):
        """
        跨批次回填的旧会话排在后面；证据同刻优先较新的任务 ID。

        @return 无。
        """
        cfg, con = self.memory()
        fixture = self.source()
        now = AT + 1_500_000
        fixture.thread("today-a", at=AT + 3000, text="今日第一项必须核对发布结果。")
        fixture.thread("today-z", at=AT + 3000, text="今日第二项必须核对发布结果。")
        scan(con, cfg, now)
        self.assertEqual(scan(con, cfg, now + 1)["queued"], 2)
        fixture.thread("backfill", at=AT, text="历史记录必须核对发布结果。")
        scan(con, cfg, now + 2)
        self.assertEqual(scan(con, cfg, now + 3)["queued"], 1)
        query = """
            SELECT s.thread_id,j.state FROM distill_jobs j JOIN sessions s ON s.id=j.session_id ORDER BY j.id
        """
        self.assertEqual(self.ws.query(query), [("today-a", "queued"), ("today-z", "queued"), ("backfill", "queued")])
        tick = now + 4
        self.assertEqual(distill(con, cfg, tick, limit=1, clock=lambda: tick)["facts_created"], 1)
        self.assertEqual(self.ws.query(query), [("today-a", "queued"), ("today-z", "done"), ("backfill", "queued")])
        self.assertEqual(distill(con, cfg, tick, limit=1, clock=lambda: tick)["facts_created"], 1)
        self.assertEqual(self.ws.query(query), [("today-a", "done"), ("today-z", "done"), ("backfill", "queued")])

    def test_equal_timestamp_pages_late_changes_and_case_sensitive_edit(self):
        """
        复合键不会漏同时间戳及回扫内的新线程，区分标识符大小写编辑。

        @return 无。
        """
        config, con = self.memory(source={"batch_size": 1})
        fixture = self.source()
        fixture.thread("aa", text="必须保留 EnableFlag")
        fixture.thread("zz")
        first = scan(con, config, AT + 1_300_000)
        self.assertEqual((first["new_events"], first["threads"]), (4, 2))
        self.assertEqual(self.ws.query("SELECT high_at,high_id FROM source_cursors"), [(AT, "zz")])
        fixture.thread("earlier", at=AT - 1000)
        fixture.update("aa", at=AT + 20, text="必须保留 enableFlag")
        second = scan(con, config, AT + 1_300_010)
        self.assertEqual((second["new_events"], second["updated_events"]), (2, 1))
        versions = self.ws.query("SELECT revision,current,excerpt FROM source_events WHERE message_id='aa:user' ORDER BY revision")
        self.assertEqual([(r, active) for r, active, _ in versions], [(1, 0), (2, 1)])
        self.assertIn("enableFlag", versions[1][2])
        fixture.update("aa", at=AT + 30, deleted=True)
        scan(con, config, AT + 1_301_000)
        self.assertEqual(self.ws.query("SELECT count(*) FROM source_events WHERE message_id='aa:user' AND current=1"), [(0,)])

    def test_pending_outside_overlap_busy_and_policy_change(self):
        """
        超过重叠窗口的 pending 仍复核；阻塞解除须重新稳定。

        @return 无。
        """
        config, con = self.memory(source={"overlap_seconds": 2})
        fixture = self.source()
        fixture.thread("old", flags={"pendingApproval": True})
        fixture.thread("new", at=AT + 10_000)
        scan(con, config, AT + 1_500_000)
        scan(con, config, AT + 1_501_000)
        self.assertEqual(self.ws.query("SELECT state FROM sessions WHERE thread_id='old'"), [("busy",)])
        fixture.con.execute("UPDATE orchestration_v2_projection_threads SET payload_json='{}' WHERE thread_id='old'")
        scan(con, config, AT + 1_502_000)
        self.assertEqual(self.ws.query("SELECT stable,state FROM sessions WHERE thread_id='old'"), [(1, "watch")])
        self.assertEqual(scan(con, config, AT + 1_503_000)["queued"], 1)
        ignored = self.ws.configure(source={"ignore_projects": ["id:fixture-project"]})
        self.assertEqual(scan(con, ignored, AT + 1_504_000)["skipped"], {"ignored_project": 1})
        self.assertEqual(self.ws.query("SELECT enabled FROM projects WHERE source='t3_sqlite'"), [(0,)])

    def test_incomplete_page_keeps_cursor_until_recovery(self):
        """
        损坏记录同批的合法数据都不前进，恢复后正常获取。

        @return 无。
        """
        config, con = self.memory()
        fixture = self.source()
        fixture.thread("first")
        scan(con, config, AT + 1_300_000)
        fixture.thread("second", at=AT + 2000)
        fixture.con.execute("UPDATE orchestration_v2_projection_threads SET payload_json='{' WHERE thread_id='second'")
        with self.assertRaises(EmemError) as exc:
            scan(con, config, AT + 1_301_000)
        self.assertEqual(exc.exception.code, "E_SOURCE_SCHEMA")
        self.assertEqual(exc.exception.details["scan"]["deferred"], 1)
        self.assertEqual(self.ws.query("SELECT high_at,high_id FROM source_cursors"), [(AT, "first")])
        self.assertEqual(self.ws.query("SELECT count(*) FROM sessions"), [(1,)])
        fixture.con.execute("UPDATE orchestration_v2_projection_threads SET payload_json='{}' WHERE thread_id='second'")
        scan(con, config, AT + 1_302_000)
        self.assertEqual(self.ws.query("SELECT high_at,high_id FROM source_cursors"), [(AT + 2000, "second")])

    def test_reconcile_does_not_publish_watermark_if_later_page_changes(self):
        """
        前页已完成仍不提交对账高水位；缺行和版本变化能够重试。

        @return 无。
        """
        cfg, con = self.memory(source={"batch_size": 1, "reconcile_seconds": 1})
        fixture = self.source()
        fixture.thread("base")
        now = AT + 1_300_000
        scan(con, cfg, now)
        cursor_query = "SELECT high_at,high_id,reconciled_at FROM source_cursors"
        baseline = self.ws.query(cursor_query)
        fixture.thread("earlier-page", at=AT + 1000)
        fixture.thread("raced", at=AT + 2000)
        adapter = T3SQLiteAdapter(cfg)
        read = adapter._read

        for race in ("missing", "changed"):
            def change_on_body_read(operation, **args):
                """
                仅在后页名单与正文的真实读取之间改变隔离来源。

                @param operation 受保护读取类型。
                @param args 绑定的查询参数。
                @return 真实读取结果。
                """
                if operation == "ids" and args["ids"] == ["raced"]:
                    if race == "missing":
                        fixture.con.execute("UPDATE orchestration_v2_projection_threads SET project_id='other' WHERE thread_id='raced'")
                    else:
                        fixture.update("raced", at=AT + 3000, deleted=True)
                return read(operation, **args)

            with self.subTest(race=race), patch.object(adapter, "_read", side_effect=change_on_body_read):
                with self.assertRaises(EmemError) as failed:
                    scan(con, cfg, now + 2000, adapter=adapter)
                self.assertEqual(failed.exception.code, "E_SOURCE_DEFERRED")
                result = failed.exception.details["scan"]
                self.assertGreaterEqual(result["threads"], 1)
                self.assertEqual(result["deferred"], 1)
                self.assertEqual(result["skipped"], {"reconcile_snapshot_changed": 1})
                self.assertEqual(self.ws.query(cursor_query), baseline)
            fixture.con.execute("""
                UPDATE orchestration_v2_projection_threads SET project_id='fixture-project',updated_at=?,deleted_at=NULL
                WHERE thread_id='raced'
                """, (t3_time(AT + 2000),))
        self.assertEqual(scan(con, cfg, now + 3000)["deferred"], 0)
        self.assertEqual(self.ws.query(cursor_query), [(AT + 2000, "raced", now + 3000)])
