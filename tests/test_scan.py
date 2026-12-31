"""
以可控时钟和伪 T3 数据验证扫描事务、游标及证据撤回。

@since 2026-12-28
@author Easy Coding With Qoder
"""

from unittest.mock import patch

from easy_memory.briefs import collect_inputs
from easy_memory.compact import compact
from easy_memory.distill import distill
from easy_memory.render import render_all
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

    def test_transient_session_state_preserves_formal_briefs_but_edit_revokes_them(self):
        """
        追加未蒸馏消息和切换忙闲不抖动指纹；编辑直接证据立即在库内失效。

        @return 无。
        """
        from tests.support import file_stamp

        cfg, con = self.memory()
        source = self.source()
        source.thread("stable", text="发布前必须复核已确认规则。")
        at = AT + 1_300_000
        scan(con, cfg, at)
        scan(con, cfg, at + 1)
        distill(con, cfg, at + 2, clock=lambda: at + 2)
        compact(con, cfg, at + 3, force=True, clock=lambda: at + 3)
        render_all(con, cfg, at + 3)
        paths = sorted(cfg.home.glob("views/**/BRIEF.md"))
        self.assertEqual(len(paths), 2)
        before_files = [file_stamp(path) for path in paths]
        before_hashes = [item.source_hash for item in collect_inputs(con, cfg, at + 3).values()]
        before_db = self.ws.query("SELECT * FROM briefs ORDER BY project_id")
        revision = self.ws.query("SELECT * FROM view_state")

        source.add_run("stable", ordinal=2, at=AT + 10, text="尚未蒸馏的合成补充。", status="running")
        source.update("stable", at=AT + 10)
        before = self.ws.snapshot()
        scan(con, cfg, at + 4, dry_run=True)
        self.assertEqual(self.ws.snapshot(), before)
        scan(con, cfg, at + 4)
        self.assertEqual(self.ws.query("SELECT state FROM sessions"), [("busy",)])
        source.con.execute("UPDATE orchestration_v2_projection_runs SET status='completed',completed_at=? WHERE ordinal=2",
                           (t3_time(AT + 11),))
        source.update("stable", at=AT + 11)
        scan(con, cfg, at + 5)
        self.assertEqual(self.ws.query("SELECT state FROM sessions"), [("watch",)])
        self.assertEqual([item.source_hash for item in collect_inputs(con, cfg, at + 5).values()], before_hashes)
        self.assertEqual(self.ws.query("SELECT * FROM briefs ORDER BY project_id"), before_db)
        self.assertEqual(self.ws.query("SELECT * FROM view_state"), revision)
        self.assertEqual([file_stamp(path) for path in paths], before_files)

        source.update("stable", at=AT + 12, text="发布前必须修改直接证据。")
        scan(con, cfg, at + 6)
        self.assertEqual(self.ws.query("SELECT status FROM facts"), [("revoked",)])
        self.assertEqual(self.ws.query("SELECT brief_json FROM briefs ORDER BY project_id"), [(None,), (None,)])
        self.assertEqual([file_stamp(path) for path in paths], before_files)
        render_all(con, cfg, at + 6)
        self.assertFalse(any(path.exists() for path in paths))

    def test_scan_keeps_safe_global_brief_after_exclusion_is_persisted(self):
        """
        先安全重建再真实扫描；有事实的排除项与空项目禁用、移除均不误伤全局。

        @return 无。
        """
        from tests.support import file_stamp

        cfg, con = self.memory()
        source = self.source()
        for name in ("hidden-profile", "unused-project", "vanishing-project"):
            root = self.ws.project / name
            root.mkdir()
            source.add_project(name, root, "合成 " + name)
        marker = "我偏好使用专用合成设备。"
        source.thread("hidden-portrait", project="hidden-profile", text=marker)
        source.thread("visible-fact", text="发布前必须复核这份公开规则。")
        at = AT + 1_300_000
        scan(con, cfg, at)
        scan(con, cfg, at + 1)
        self.assertEqual(distill(con, cfg, at + 2, clock=lambda: at + 2)["facts_created"], 2)
        compact(con, cfg, at + 3, force=True, clock=lambda: at + 3)
        self.assertIn(marker, self.ws.query("SELECT brief_json FROM briefs WHERE project_id=1")[0][0])

        cfg = self.ws.configure(source={"ignore_projects": ["id:hidden-profile"]})
        secured = compact(con, cfg, at + 4, selected=1, force=True, clock=lambda: at + 4)
        self.assertEqual(secured["refreshed"], 1)
        render_all(con, cfg, at + 4)
        sql = "SELECT * FROM briefs WHERE project_id=1"
        saved = self.ws.query(sql)
        target = cfg.home / "views/global/BRIEF.md"
        before = file_stamp(target)
        self.assertNotIn(marker, target.read_text())
        cfg = self.ws.configure(source={"ignore_projects": ["id:hidden-profile", "id:unused-project"]})
        source.con.execute("DELETE FROM projection_projects WHERE project_id='vanishing-project'")
        now = at + 86_400_000
        scan(con, cfg, now)
        self.assertEqual(self.ws.query("SELECT external_id,enabled FROM projects WHERE source='t3_sqlite' ORDER BY external_id"),
                         [("fixture-project", 1), ("hidden-profile", 0), ("unused-project", 0), ("vanishing-project", 0)])
        self.assertEqual(self.ws.query(sql), saved)
        cfg = self.ws.configure(source={"ignore_projects": ["id:hidden-profile"]})
        now += 1
        scan(con, cfg, now)
        self.assertEqual(self.ws.query("SELECT enabled FROM projects WHERE external_id='unused-project'"), [(1,)])
        overall = collect_inputs(con, cfg, now)[1]
        self.assertTrue(overall.formal)
        self.assertFalse(overall.global_dirty)
        result = compact(con, cfg, now, clock=lambda: now)
        self.assertEqual((result["refreshed"], result["provider_calls"], result["items"][-1]["trigger"]), (0, 0, "not_due"))
        render_all(con, cfg, now)
        self.assertEqual(self.ws.query(sql), saved)
        self.assertEqual(file_stamp(target), before)

    def _assert_global_brief_after_restore(self, *, ageing: str | None = None, keep_hidden: bool = False) -> None:
        """
        走真实扫描、整理和渲染，核对恢复后当天的正文及次日实际 HTTP 请求。

        @param ageing 待恢复项目的老化方式；None 表示仍有有效输入。
        @param keep_hidden 恢复后是否仍排除另一个有有效画像的项目。
        @return 无。
        """
        from easy_memory.database import transaction
        from easy_memory.facts import add_fact
        from easy_memory.models import Kind
        from easy_memory.util import DAY_MS
        from tests.fixtures.http_stub import HTTPStub
        from tests.support import file_stamp
        from tests.test_compact import request_body, valid_response

        cfg, con = self.memory()
        source = self.source()
        hidden = ["restore-project", "still-hidden"] if keep_hidden else ["restore-project"]
        for name in hidden:
            root = self.ws.project / name
            root.mkdir()
            source.add_project(name, root)
        scan(con, cfg, AT)
        projects = {row["external_id"]: row for row in con.execute("SELECT * FROM projects WHERE source='t3_sqlite'")}
        restored = projects["restore-project"]
        profile = "我偏好使用合成便携设备。"
        excluded_profile = "我偏好使用另一套合成设备。"
        with transaction(con):
            add_fact(con, cfg, projects["fixture-project"], Kind.RULE, "所有项目提交前必须复核。", AT)
            add_fact(con, cfg, restored, Kind.NOTE if ageing == "window" else Kind.PREFERENCE,
                     "一次性合成进展。" if ageing == "window" else profile, AT, AT + 300 if ageing == "expiry" else None)
            if keep_hidden:
                add_fact(con, cfg, projects["still-hidden"], Kind.PREFERENCE, excluded_profile, AT)
        first = AT + 1
        self.assertEqual(compact(con, cfg, first, force=True, clock=lambda: first)["refreshed"], len(hidden) + 2)
        original = collect_inputs(con, cfg, first)[1].body
        self.assertIn(restored["project_key"], {row["project"] for row in original["workstreams"]})

        with HTTPStub() as server:
            server.respond = valid_response
            distill_options = {"provider": "openai_compatible", "openai_compatible":
                               {"base_url": server.base, "model": "fixture-model"}}
            ignore = [f"id:{name}" for name in hidden]
            cfg = self.ws.configure(distill=distill_options, source={"ignore_projects": ignore})
            secured_at = AT + (21 * DAY_MS if ageing == "window" else 0) + 1000
            secured = compact(con, cfg, secured_at, selected=1, force=True, clock=lambda: secured_at)
            self.assertEqual((secured["refreshed"], secured["provider_calls"]), (1, 1))
            render_all(con, cfg, secured_at)
            target = cfg.home / "views/global/BRIEF.md"
            stamp = file_stamp(target)
            sql = "SELECT brief_json,generated_at,last_compacted_at,pending_global FROM briefs WHERE project_id=1"
            saved = self.ws.query(sql)
            self.assertNotIn(restored["project_key"], saved[0][0])
            self.assertNotIn(profile, target.read_text())
            disabled_sql = "SELECT external_id FROM projects WHERE enabled=0 ORDER BY external_id"
            scan(con, cfg, secured_at + 1)
            self.assertEqual(self.ws.query(disabled_sql), [(name,) for name in hidden])
            self.assertEqual(self.ws.query(sql), saved)

            cfg = self.ws.configure(distill=distill_options, source={"ignore_projects": ignore[1:]})
            today = secured_at + 2
            scan(con, cfg, today)
            self.assertEqual(self.ws.query(disabled_sql), [(name,) for name in hidden[1:]])
            inputs = collect_inputs(con, cfg, today)
            self.assertEqual(bool(inputs[restored["id"]].facts), ageing is None)
            self.assertTrue(inputs[1].formal)
            self.assertEqual((inputs[1].last_compacted_at, inputs[1].global_dirty), (secured_at, ageing is None))
            report = compact(con, cfg, today, clock=lambda: today)
            self.assertEqual((report["items"][-1]["trigger"], report["provider_calls"]), ("not_due", 0))
            render_all(con, cfg, today)
            self.assertEqual(self.ws.query(sql), saved)
            self.assertEqual(file_stamp(target), stamp)

            tomorrow = today + DAY_MS
            scan(con, cfg, tomorrow)
            report = compact(con, cfg, tomorrow, clock=lambda: tomorrow)
            render_all(con, cfg, tomorrow)
            if ageing is None:
                self.assertEqual((report["items"][-1]["trigger"], report["provider_calls"], len(server.requests)), ("daily", 1, 2))
                packet = request_body(server.requests[-1][3])
                self.assertEqual(packet["scope"], "global")
                self.assertIn(profile, [fact["text"] for fact in packet["facts"]])
                self.assertEqual(self.ws.query(sql)[0][2], tomorrow)
            else:
                self.assertEqual((report["items"][-1]["trigger"], report["provider_calls"], len(server.requests)), ("not_due", 0, 1))
                self.assertEqual(self.ws.query(sql), saved)
                self.assertEqual(file_stamp(target), stamp)
            if keep_hidden:
                self.assertNotIn(excluded_profile, target.read_text())
                self.assertNotIn(excluded_profile, server.requests[0][3]["messages"][1]["content"])

    def test_restoring_active_project_keeps_global_brief_until_next_day(self):
        """
        恢复有效项目当日保留正文和生成时间，次日只发一次有新材料的全局请求。

        @return 无。
        """
        self._assert_global_brief_after_restore()

    def test_restoring_expired_project_does_not_refresh_global_brief(self):
        """
        恢复仅有自然到期事实的项目，不改变正式正文或发送重复请求。

        @return 无。
        """
        self._assert_global_brief_after_restore(ageing="expiry")

    def test_restoring_project_outside_window_keeps_other_hidden_profile_safe(self):
        """
        两个项目都排除后只恢复已跨窗项目，保留安全正文及对另一画像的隔离。

        @return 无。
        """
        self._assert_global_brief_after_restore(ageing="window", keep_hidden=True)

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
