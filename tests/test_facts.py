"""
验证事实的两条时间轴、证据撤回及遗忘后的重复采集。

@since 2026-12-28
@author Easy Coding With Qoder
"""

from easy_memory.database import transaction
from easy_memory.distill import distill
from easy_memory.errors import EmemError
from easy_memory.facts import add_fact, correct_fact, expire_facts, forget_fact, insert_candidates, revoke_evidence
from easy_memory.models import CandidateFact, Evidence, Kind
from easy_memory.scan import scan
from easy_memory.search import show
from tests.support import AT, IsolatedTest


class FactsTest(IsolatedTest):

    """
    事实写入、失效的原子性与证据链一致性。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def test_manual_versions_repeated_correction_and_expiry(self):
        """
        纠正创建新 ID，关闭两条旧时间轴，并原子维护两个索引。

        @return 无。
        """
        cfg, con = self.memory()
        scope = con.execute("SELECT * FROM projects WHERE id=1").fetchone()
        with transaction(con):
            first = add_fact(con, cfg, scope, Kind.RULE, "发布要检查 original_flag", AT)
            duplicate = add_fact(con, cfg, scope, Kind.RULE, "发布要检查 original_flag", AT + 1)
            result = correct_fact(con, cfg, first["public_id"], "发布要检查 final_flag", AT + 10, expiry=AT + 40)
        old_id, new_id = result["old_id"], result["new_id"]
        self.assertEqual(duplicate, {"public_id": old_id, "created": False})
        self.assertNotEqual(old_id, new_id)
        self.assertEqual(self.ws.query("SELECT status,occurred_at,valid_from,valid_to,recorded_at,retired_at FROM facts ORDER BY id"),
                         [("superseded", AT, AT, AT + 10, AT, AT + 10), ("active", AT + 10, AT + 10, None, AT + 10, None)])
        detail = show(con, cfg, old_id, AT + 11)
        self.assertEqual(detail["superseded_by"], new_id)
        with self.assertRaises(EmemError) as error, transaction(con):
            correct_fact(con, cfg, old_id, "不得再次修改", AT + 20)
        self.assertEqual(error.exception.code, "E_CONFLICT")
        self.assertEqual(self.ws.query("SELECT count(*) FROM facts_fts WHERE facts_fts MATCH 'original_flag'"), [(0,)])
        self.assertEqual(self.ws.query("SELECT count(*) FROM facts_cjk_fts"), [(1,)])
        with transaction(con):
            self.assertEqual(expire_facts(con, AT + 39), 0)
            self.assertEqual(expire_facts(con, AT + 40), 1)
        self.assertEqual(show(con, cfg, new_id, AT + 40)["status"], "expired")
        for table in ("facts_fts", "facts_cjk_fts", "fact_entities"):
            self.assertEqual(self.ws.query(f"SELECT count(*) FROM {table}"), [(0,)])

    def test_shared_evidence_retains_independently_supported_fact(self):
        """
        遗忘清除共享证据，另一条仍有独立真人支持的事实保持可见。

        @return 无。
        """
        cfg, con = self.memory()
        f = self.source()
        run = f.thread(text="发布必须校验版本")
        f.message("independent", "thread-01", run, AT - 1, "发布必须复核清单")
        scan(con, cfg, AT + 1_300_000)
        scan(con, cfg, AT + 1_300_001)
        picked = con.execute("SELECT id,message_id,excerpt FROM source_events WHERE role='user' ORDER BY occurred_at").fetchall()
        shared, independent = [Evidence(f"e{i}", "user", r["excerpt"], r["id"]) for i, r in enumerate(picked, 1)]
        task = con.execute("SELECT id FROM distill_jobs").fetchone()[0]
        project = con.execute("SELECT id FROM projects WHERE source='t3_sqlite'").fetchone()[0]
        now = AT + 1_300_002
        with transaction(con):
            insert_candidates(con, project, task, (
                CandidateFact(Kind.RULE, "校验版本", (shared,)),
                CandidateFact(Kind.RULE, "复核清单", (shared, independent)),
            ), "rule_only", now)
        first, second = [r[0] for r in con.execute("SELECT public_id FROM facts ORDER BY id")]
        with transaction(con):
            forget_fact(con, first, now + 1)
        self.assertEqual(self.ws.query("SELECT status FROM facts ORDER BY id"), [("deleted",), ("active",)])
        self.assertEqual(show(con, cfg, second, now + 2)["evidence"][0]["message_id"], "independent")
        self.assertEqual(con.execute("SELECT excerpt,current FROM source_events WHERE id=?", (shared.event_id,)).fetchone()[:], (None, 0))
        with transaction(con):
            revoke_evidence(con, independent.event_id, now + 3)
        self.assertEqual(show(con, cfg, second, now + 4)["status"], "revoked")

    def test_forget_entire_chain_blocks_rescan_and_leaves_no_index(self):
        """
        将自动事实纠正后从任一版本遗忘，重新采集也不恢复已删除内容。

        @return 无。
        """
        cfg, con = self.memory()
        source = self.source()
        source.thread()
        now = AT + 1_300_000
        scan(con, cfg, now)
        scan(con, cfg, now + 1)
        self.assertEqual(distill(con, cfg, now + 2, clock=lambda: now + 2)["facts_created"], 1)
        first = con.execute("SELECT public_id FROM facts").fetchone()[0]
        with transaction(con):
            second = correct_fact(con, cfg, first, "发布必须保留完整记录", now + 10)["new_id"]
            forgotten = forget_fact(con, first, now + 11)
        self.assertEqual(forgotten, {"forgotten_versions": 2, "tombstones": 4})
        source.update("thread-01", at=AT + 100, text="发布前必须保留检查记录")
        scan(con, cfg, now + 20)
        scan(con, cfg, now + 21)
        self.assertEqual(distill(con, cfg, now + 22, clock=lambda: now + 22)["facts_created"], 0)
        for public_id in (first, second):
            with self.assertRaises(EmemError) as error:
                show(con, cfg, public_id, now + 23)
            self.assertEqual(error.exception.code, "E_NOT_FOUND")
        self.assertEqual(self.ws.query("SELECT count(*) FROM source_events WHERE role='user' AND excerpt IS NOT NULL"), [(0,)])
        self.assertEqual(self.ws.query("SELECT status,body FROM facts ORDER BY id"), [("deleted", ""), ("deleted", "")])
        for table in ("facts_fts", "facts_cjk_fts", "fact_entities", "fact_evidence"):
            self.assertEqual(self.ws.query(f"SELECT count(*) FROM {table}"), [(0,)])
