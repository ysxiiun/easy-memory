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

    def test_v031_b0_02_legacy_expiry_requires_new_user_event(self):
        """
        模拟 0.3.0 的原始到期状态，重跑助手更新与新真人确认的真实采集链路。

        @return 无。
        """
        from easy_memory.compact import compact
        from easy_memory.search import search
        from easy_memory.util import DAY_MS

        cfg, con = self.memory()
        source = self.source()
        text = "待办：复核归档。"
        source.thread("legacy-expiry", text=text)
        at = AT + 60 * DAY_MS
        scan(con, cfg, at)
        scan(con, cfg, at + 1)
        self.assertEqual(distill(con, cfg, at + 2, clock=lambda: at + 2)["facts_created"], 1)
        # 保留旧版 14 天 TTL 的等价数据库状态，测试不依赖 Git 历史。
        with transaction(con):
            con.execute("UPDATE facts SET expires_at=occurred_at+?", (14 * DAY_MS,))
            self.assertEqual(expire_facts(con, at + 2), 1)
        before = self.ws.query("SELECT * FROM facts")
        self.assertEqual(self.ws.query("SELECT status,expires_at FROM facts"), [("expired", AT - 2 + 14 * DAY_MS)])

        source.update_reply("legacy-expiry", at=at + 100, text="已知悉。")
        replay = at + 1_400_000
        first = scan(con, cfg, replay)
        self.assertEqual((first["new_events"], first["updated_events"]), (0, 1))
        scan(con, cfg, replay + 1)
        result = distill(con, cfg, replay + 2, clock=lambda: replay + 2)
        self.assertEqual((result["done"], result["facts_created"]), (1, 0))
        self.assertEqual(self.ws.query("SELECT * FROM facts"), before)
        self.assertEqual(search(con, cfg, "复核归档", replay + 2)["items"], [])
        self.assertEqual(compact(con, cfg, replay + 2, force=True, clock=lambda: replay + 2)["refreshed"], 0)
        self.assertEqual(self.ws.query("SELECT count(*) FROM facts_fts"), [(0,)])

        source.thread("legacy-renewed", at=replay + 100, text=text)
        confirm = replay + 1_400_000
        scan(con, cfg, confirm)
        scan(con, cfg, confirm + 1)
        self.assertEqual(distill(con, cfg, confirm + 2, clock=lambda: confirm + 2)["facts_created"], 1)
        self.assertEqual(self.ws.query("SELECT status,expires_at FROM facts ORDER BY id"),
                         [("expired", AT - 2 + 14 * DAY_MS), ("active", None)])
        self.assertEqual(self.ws.query("""
            SELECT e.message_id FROM facts f JOIN fact_evidence x ON x.fact_id=f.id
            JOIN source_events e ON e.id=x.event_id WHERE f.status='active'
            """), [("legacy-renewed:user",)])

    def test_v031_b2_01_legacy_compound_fragments_need_independent_user_evidence(self):
        """
        旧复合事实的受治理片段不随助手重放复活，原证据的无关规则仍可形成事实。

        @return 无。
        """
        import json

        from easy_memory.compact import compact
        from easy_memory.facts import _fact_digest, _insert
        from easy_memory.search import search
        from easy_memory.util import DAY_MS, now_ms

        cfg, con = self.memory()
        source = self.source()
        task = "待办：核验订单；待办：检查账单；仍需跟进。"
        local, shared = "本仓必须使用 Java 17", "所有项目提交前必须复核。"
        previous, manual = "我偏好中文回复", "我偏好英文回复。"
        preference = "；".join((previous, local, shared))
        source.thread("compound-task", text=task)
        source.thread("compound-preference", text=preference)
        at = now_ms()
        scan(con, cfg, at)
        proofs = {row["message_id"]: row for row in con.execute("""
            SELECT e.id,e.message_id,e.occurred_at,s.project_id FROM source_events e
            JOIN sessions s ON s.id=e.session_id WHERE e.role='user'
            """)}
        # 复用真实写库协议构造 0.3.0 复合事实，日常单测不依赖 Git 历史。
        with transaction(con):
            for key, kind, body in (("compound-task:user", Kind.TASK, task),
                                    ("compound-preference:user", Kind.PREFERENCE, preference)):
                proof = proofs[key]
                occurred = proof["occurred_at"]
                is_task = kind == Kind.TASK
                public_id = _insert(con, proof["project_id"], kind, body, _fact_digest(kind, body), (proof["id"],), at,
                                    occurred=occurred, status="expired" if is_task else "active", origin="rule_only",
                                    expiry=occurred + 14 * DAY_MS if is_task else None)
        self.assertEqual(self.ws.call("correct", public_id, manual)[0]["status"], "active")
        saved = self.ws.query("SELECT * FROM facts ORDER BY id")
        links = self.ws.query("SELECT * FROM fact_evidence ORDER BY fact_id,event_id")
        self.assertEqual(self.ws.query("SELECT status,expires_at FROM facts ORDER BY id"),
                         [("expired", AT - 2 + 14 * DAY_MS), ("superseded", None), ("active", None)])

        for key in ("compound-task", "compound-preference"):
            source.update_reply(key, at=at + 100, text="仅更新助手回复。")
        replay = at + 1_400_000
        first = scan(con, cfg, replay)
        self.assertEqual((first["new_events"], first["updated_events"]), (0, 2))
        scan(con, cfg, replay + 1)
        result = distill(con, cfg, replay + 2, clock=lambda: replay + 2)
        self.assertEqual((result["done"], result["facts_created"], result["provider_calls"]), (2, 2, 0))
        self.assertEqual(self.ws.query("SELECT * FROM facts ORDER BY id LIMIT 3"), saved)
        self.assertEqual(self.ws.query("SELECT * FROM fact_evidence ORDER BY fact_id,event_id LIMIT 3"), links)
        self.assertCountEqual(self.ws.query("SELECT kind,body FROM facts WHERE status='active'"),
                              [("preference", manual), ("rule", local), ("rule", shared)])
        for term in ("核验订单", "检查账单", "中文回复"):
            self.assertFalse(search(con, cfg, term, replay + 2)["items"])
        compact(con, cfg, replay + 2, force=True, clock=lambda: replay + 2)
        brief = json.loads(self.ws.query("SELECT brief_json FROM briefs WHERE project_id=1")[0][0])
        self.assertCountEqual(brief["preferences"].splitlines(), (manual, shared))

        source.thread("new-task", at=replay + 100, text="待办：核验订单。")
        source.thread("new-preference", at=replay + 100, text=previous + "。")
        confirm = replay + 1_400_000
        scan(con, cfg, confirm)
        scan(con, cfg, confirm + 1)
        self.assertEqual(distill(con, cfg, confirm + 2, clock=lambda: confirm + 2)["facts_created"], 2)
        self.assertCountEqual(self.ws.query("""
            SELECT f.kind,f.body,e.message_id FROM facts f JOIN fact_evidence x ON f.id=x.fact_id
            JOIN source_events e ON e.id=x.event_id WHERE f.status='active' AND f.kind IN ('preference','task') AND e.role='user'
            """), [("task", "待办：核验订单。", "new-task:user"), ("preference", previous + "。", "new-preference:user")])
        self.assertEqual(self.ws.query("SELECT * FROM facts ORDER BY id LIMIT 3"), saved)

    def _check_legacy_compound_replay(self, *, govern_first: bool) -> None:
        """
        核验 0.3.0 复合事实、仅助手重放与生命周期治理的两种处理顺序。

        @param govern_first 是否在重放前到期和人工纠偏。
        @return 无。
        """
        from easy_memory.compact import compact
        from easy_memory.facts import _fact_digest, _insert
        from easy_memory.search import search
        from easy_memory.util import DAY_MS, now_ms
        from tests.fixtures.http_stub import HTTPStub
        from tests.test_compact import request_body, valid_response

        w = self.ws
        cfg, con = self.memory()
        source = self.source()
        task = "待办：核验订单；待办：检查账单。"
        local, shared = "本仓必须使用 Java 17", "所有项目提交前必须复核。"
        preference, manual = f"我偏好中文回复；{local}；{shared}", "我偏好英文回复。"
        started = now_ms() - 60 * DAY_MS
        expiry = started - 2 + 14 * DAY_MS
        source.thread("compound-task", at=started, text=task)
        source.thread("compound-preference", at=started, text=preference)
        seeded = started + 1_400_000
        scan(con, cfg, seeded - 2)
        self.assertEqual(scan(con, cfg, seeded - 1)["queued"], 2)

        # 保留旧版的完整正文、TTL 和已消费证据，单测不依赖 Git 历史。
        originals = {}
        with transaction(con):
            for row in con.execute("""
                SELECT j.id AS job_id,s.project_id,e.message_id,e.id,e.occurred_at,e.excerpt
                FROM distill_jobs j JOIN sessions s ON s.id=j.session_id
                JOIN job_events x ON x.job_id=j.id JOIN source_events e ON e.id=x.event_id
                WHERE e.role='user' ORDER BY j.id
                """):
                kind = Kind.TASK if row["message_id"] == "compound-task:user" else Kind.PREFERENCE
                body = row["excerpt"]
                originals[kind] = _insert(con, row["project_id"], kind, body, _fact_digest(kind, body),
                                          (row["id"],), seeded, occurred=row["occurred_at"], status="active",
                                          origin="rule_only", expiry=expiry if kind == Kind.TASK else None,
                                          job=row["job_id"])
            con.execute("UPDATE distill_jobs SET state='done',finished_at=?", (seeded,))
            con.execute("UPDATE sessions SET state='clean'")
        self.assertCountEqual(w.query("SELECT kind,body,status,expires_at FROM facts"),
                              [("task", task, "active", expiry), ("preference", preference, "active", None)])

        def govern():
            """在旧 TTL 的边界到期，并通过真实 CLI 创建人工偏好版本。"""
            with transaction(con):
                self.assertEqual(expire_facts(con, expiry), 1)
            self.assertEqual(w.call("correct", originals[Kind.PREFERENCE], manual)[0]["status"], "active")

        if govern_first:
            govern()
        replay = now_ms() if govern_first else started + DAY_MS
        for thread in ("compound-task", "compound-preference"):
            source.update_reply(thread, at=replay - 1_300_000, text="仅更新助手回复。")
        scanned = scan(con, cfg, replay)
        self.assertEqual((scanned["new_events"], scanned["updated_events"]), (0, 2))
        self.assertEqual(scan(con, cfg, replay + 1)["queued"], 2)
        result = distill(con, cfg, replay + 2, clock=lambda: replay + 2)
        self.assertEqual((result["done"], result["facts_created"], result["provider_calls"]), (2, 2, 0))
        if not govern_first:
            self.assertCountEqual(w.query("SELECT public_id,kind,body,expires_at FROM facts WHERE status='active' AND kind<>'rule'"),
                                  [(originals[Kind.TASK], "task", task, expiry),
                                   (originals[Kind.PREFERENCE], "preference", preference, None)])
            govern()

        self.assertCountEqual(w.query("SELECT kind,body,status,expires_at FROM facts"),
                              [("task", task, "expired", expiry), ("preference", preference, "superseded", None),
                               ("preference", manual, "active", None),
                               ("rule", local, "active", None), ("rule", shared, "active", None)])
        self.assertCountEqual(w.query("""
            SELECT f.body,e.message_id FROM facts f JOIN fact_evidence x ON x.fact_id=f.id
            JOIN source_events e ON e.id=x.event_id WHERE e.role='user'
            """), [(task, "compound-task:user"), (preference, "compound-preference:user"),
                    (local, "compound-preference:user"), (shared, "compound-preference:user")])
        active_ids = w.query("SELECT id FROM facts WHERE status='active' ORDER BY id")
        for table in ("facts_fts", "facts_cjk_fts"):
            self.assertEqual(w.query(f"SELECT rowid FROM {table} ORDER BY rowid"), active_ids)

        checked = max(now_ms(), replay + 3)
        self.assertEqual(compact(con, cfg, checked, force=True, clock=lambda: checked)["refreshed"], 2)
        project_brief, project_raw = w.call("brief", "--cwd", str(w.project))
        global_brief, global_raw = w.call("brief", "--global")
        self.assertEqual((project_brief["state"], global_brief["state"]), ("ready", "ready"))
        self.assertIn(local, project_raw.decode())
        self.assertCountEqual(global_brief["brief"]["preferences"].splitlines(), (manual, shared))
        with HTTPStub() as server:
            server.respond = valid_response
            external = w.configure(distill={"provider": "openai_compatible", "openai_compatible":
                                            {"base_url": server.base, "model": "fixture-model"}})
            sent = compact(con, external, checked, selected=1, force=True, clock=lambda: checked)
            self.assertEqual((sent["provider_calls"], sent["fallback"]), (1, 0))
            request, = server.requests
        packet = request_body(request[3])
        self.assertEqual(packet["scope"], "global")
        projection, = packet["projects"]
        self.assertEqual(projection["project"], project_brief["project"])
        self.assertCountEqual([(fact["kind"], fact["text"]) for fact in packet["facts"]],
                              [("preference", manual), ("rule", shared)])
        for term in ("核验订单", "检查账单", "中文回复"):
            self.assertEqual(search(con, cfg, term, checked)["items"], [])
            self.assertNotIn(term, project_raw.decode())
            self.assertNotIn(term, global_raw.decode())
            self.assertNotIn(term, request[3]["messages"][1]["content"])

    def test_v031_b3_01_replay_before_expire_and_correct(self):
        """先重放活动复合事实，再到期或纠偏，不生成脱离原生命周期的分句。"""
        self._check_legacy_compound_replay(govern_first=False)

    def test_v031_b3_01_expire_and_correct_before_replay(self):
        """先到期及纠偏再重放，旧同类分句不回灌，不同种类的规则仍入库。"""
        self._check_legacy_compound_replay(govern_first=True)

    def test_v031_b3_01_active_compound_merges_same_digest_evidence(self):
        """完整摘要一致的活动复合事实可追加助手和新真人证据，不创建新版本。"""
        cfg, con = self.memory()
        source = self.source()
        text = "待办：核验订单；待办：检查账单。"
        run = source.thread("same-digest", text=text)
        source.message("fresh-task", "same-digest", run, AT - 1, text)
        at = AT + 1_400_000
        scan(con, cfg, at)
        scan(con, cfg, at + 1)
        proofs = {r["message_id"]: Evidence(str(r["id"]), r["role"], r["excerpt"], r["id"])
                  for r in con.execute("SELECT * FROM source_events")}
        job, project = con.execute("SELECT j.id,s.project_id FROM distill_jobs j JOIN sessions s ON s.id=j.session_id").fetchone()
        old = proofs["same-digest:user"]
        with transaction(con):
            initial = CandidateFact(Kind.TASK, text, (old,))
            self.assertEqual(insert_candidates(con, project, job, (initial,), "rule_only", at + 2), 1)
            for key in ("same-digest:reply", "fresh-task"):
                confirmed = CandidateFact(Kind.TASK, text, (old, proofs[key]))
                self.assertEqual(insert_candidates(con, project, job, (confirmed,), "rule_only", at + 3), 0)
        self.assertEqual(self.ws.query("SELECT status,body FROM facts"), [("active", text)])
        self.assertCountEqual(self.ws.query("""
            SELECT e.message_id FROM fact_evidence x JOIN source_events e ON e.id=x.event_id
            """), [("same-digest:user",), ("same-digest:reply",), ("fresh-task",)])

    def test_v031_b3_01_mixed_proofs_require_clean_independent_confirmation(self):
        """活动复合偏好已消费旧键，混合证据只保留清洁且直接支持的新真人确认。"""
        from easy_memory.facts import _fact_digest, _insert
        from easy_memory.models import EvidencePacket
        from easy_memory.validation import validate_candidates

        cfg, con = self.memory()
        source = self.source()
        text = "我偏好中文回复。"
        compound = "我偏好中文回复；所有项目提交前必须复核。"
        run = source.thread("mixed-proofs", text=compound)
        source.message("fresh-redacted", "mixed-proofs", run, AT - 1, text + "\n[已脱敏]")
        source.message("fresh-clean", "mixed-proofs", run, AT, text)
        at = AT + 1_400_000
        scan(con, cfg, at)
        scan(con, cfg, at + 1)
        proofs = {r["message_id"]: Evidence(str(r["id"]), r["role"], r["excerpt"], r["id"])
                  for r in con.execute("SELECT * FROM source_events WHERE role='user'")}
        job, project = con.execute("SELECT j.id,s.project_id FROM distill_jobs j JOIN sessions s ON s.id=j.session_id").fetchone()
        old = proofs["mixed-proofs:user"]
        packet = EvidencePacket("p_fixture", tuple(proofs.values()))
        with transaction(con):
            _insert(con, project, Kind.PREFERENCE, compound, _fact_digest(Kind.PREFERENCE, compound), (old.event_id,),
                    at + 2, occurred=AT - 2, status="active", origin="rule_only", expiry=None, job=job)
            for key, created in (("fresh-redacted", 0), ("fresh-clean", 1)):
                fresh = proofs[key]
                confirmed = validate_candidates({"facts": [{"kind": "preference", "text": text,
                                                            "evidence_ids": [old.id, fresh.id]}]}, packet)
                self.assertEqual(confirmed[0].evidence, (old, fresh))
                self.assertEqual(insert_candidates(con, project, job, confirmed, "rule_only", at + 3), created)
        self.assertEqual(self.ws.query("""
            SELECT f.status,f.body,e.message_id FROM facts f JOIN fact_evidence x ON x.fact_id=f.id
            JOIN source_events e ON e.id=x.event_id ORDER BY f.id,e.id
            """), [("active", compound, "mixed-proofs:user"), ("active", text, "fresh-clean")])

    def test_v031_b2_03_opposite_rules_ignore_only_final_punctuation_in_conflict_check(self):
        """
        同消息及跨消息的分号变体不产生同时有效的正反规则，原始正文不变。

        @return 无。
        """
        import json

        from easy_memory.compact import compact
        from easy_memory.util import DAY_MS

        cfg, con = self.memory()
        source = self.source()
        positive, negative = "所有项目必须复核", "所有项目禁止复核。"
        former, latter = "所有项目必须核对收件人、金额。", "所有项目禁止核对收件人、金额"
        personal = "我长期使用 macOS。"
        source.thread("same-message", text=positive + "；" + negative)
        source.thread("earlier-rule", text=former)
        at = AT + 1_400_000
        scan(con, cfg, at)
        scan(con, cfg, at + 1)
        self.assertEqual(distill(con, cfg, at + 2, clock=lambda: at + 2)["facts_created"], 3)

        source.thread("later-rule", at=AT + DAY_MS, text=latter + ";" + personal)
        at += DAY_MS
        scan(con, cfg, at)
        scan(con, cfg, at + 1)
        self.assertEqual(distill(con, cfg, at + 2, clock=lambda: at + 2)["facts_created"], 2)
        self.assertCountEqual(self.ws.query("SELECT status,body FROM facts WHERE kind='rule'"),
                              [("active", positive), ("review", negative), ("active", former), ("review", latter)])
        compact(con, cfg, at + 3, force=True, clock=lambda: at + 3)
        result = json.loads(self.ws.query("SELECT brief_json FROM briefs WHERE project_id=1")[0][0])
        self.assertCountEqual(result["preferences"].splitlines(), (personal, positive, former))

    def test_v031_b0_04_preference_replay_and_unrelated_proofs_never_keep_it_active(self):
        """
        用真实供应商路径绑定、重新确认和撤销偏好，核验存量误绑也不维持活动状态。

        @return 无。
        """
        import json

        from easy_memory.facts import unindex_fact
        from easy_memory.search import search
        from tests.fixtures.http_stub import HTTPStub
        from tests.test_compact import completion

        w = self.ws
        local, con = self.memory()
        source = self.source()
        text = "我偏好中文回复。"
        run = source.thread("old-review", text=text)
        source.message("unrelated-ticket", "old-review", run, AT - 1, "请核对票据。")
        at = AT + 1_400_000
        scan(con, local, at)
        scan(con, local, at + 1)
        with HTTPStub() as server:
            def respond(payload):
                """
                同时引用直接证据和无关真人证据，检查只绑定直接支持。

                @param payload 外部蒸馏请求。
                @return 合成候选与已知用量。
                """
                pack = json.loads(payload["messages"][1]["content"])
                ids = [e["id"] for e in pack["evidence"] if e["role"] == "user"]
                self.assertEqual(len(ids), 2)
                return completion({"facts": [{"kind": "preference", "text": text, "evidence_ids": ids}]})

            server.respond = respond
            cfg = w.configure(distill={"provider": "openai_compatible", "openai_compatible":
                                       {"base_url": server.base, "model": "fixture-model"}})
            result = distill(con, cfg, at + 2, clock=lambda: at + 2)
            self.assertEqual((result["done"], result["facts_created"], result["provider_calls"]), (1, 1, 1))
        old, = w.query("SELECT id FROM facts")
        proof_query = """
            SELECT f.status,e.message_id FROM facts f JOIN fact_evidence x ON x.fact_id=f.id
            JOIN source_events e ON e.id=x.event_id ORDER BY f.id,e.id
            """
        self.assertEqual(w.query(proof_query), [("active", "old-review:user")])
        with transaction(con):
            con.execute("UPDATE facts SET status='review' WHERE id=?", old)
            unindex_fact(con, old[0])
        cfg = w.configure()
        source.thread("new-confirmation", at=AT + 100, text=text)
        scan(con, cfg, at + 3)
        scan(con, cfg, at + 4)
        self.assertEqual(distill(con, cfg, at + 5, clock=lambda: at + 5)["facts_created"], 1)
        self.assertEqual(w.query(proof_query), [("review", "old-review:user"), ("active", "new-confirmation:user")])

        edited = at + 200
        source.update_reply("old-review", at=edited, text="仅助手回复已更新。")
        replay = edited + 1_400_000
        scan(con, cfg, replay)
        scan(con, cfg, replay + 1)
        result = distill(con, cfg, replay + 2, clock=lambda: replay + 2)
        self.assertEqual((result["done"], result["facts_created"]), (1, 0))
        self.assertEqual(w.query(proof_query), [("review", "old-review:user"), ("active", "new-confirmation:user")])

        # 复现修复前留下的两类误绑，确认撤销重评不依赖修复后的写入路径。
        con.execute("""
            INSERT INTO fact_evidence SELECT f.id,e.id FROM facts f, source_events e
            WHERE f.status='active' AND e.message_id IN ('old-review:user','unrelated-ticket')
            """)
        source.update("new-confirmation", at=replay + 100, text="请看另一张票据。")
        scan(con, cfg, replay + 1_400_000)
        self.assertEqual(w.query("SELECT status FROM facts ORDER BY id"), [("review",), ("revoked",)])
        self.assertEqual(search(con, cfg, "中文回复", replay + 1_400_000)["items"], [])
        self.assertEqual(w.query("SELECT count(*) FROM facts_fts"), [(0,)])

    def test_v031_b0_05_cli_rejects_correction_of_review_with_successor(self):
        """
        已有后继的待审 ID 返回 E_CONFLICT；活动后继可纠偏，旧 ID 仍可整链遗忘。

        @return 无。
        """
        from easy_memory.facts import unindex_fact

        w = self.ws
        cfg, con = self.memory()
        source = self.source()
        text = "我偏好中文回复。"
        source.thread(text=text)
        at = AT + 1_400_000
        scan(con, cfg, at)
        project = con.execute("SELECT * FROM projects WHERE external_id='fixture-project'").fetchone()
        with transaction(con):
            review = add_fact(con, cfg, project, Kind.PREFERENCE, text, at)["public_id"]
            fid = con.execute("UPDATE facts SET status='review' WHERE public_id=? RETURNING id", (review,)).fetchone()[0]
            unindex_fact(con, fid)
        scan(con, cfg, at + 1)
        self.assertEqual(distill(con, cfg, at + 2, clock=lambda: at + 2)["facts_created"], 1)
        active = w.query("SELECT public_id FROM facts WHERE status='active' AND supersedes_id=?", (fid,))[0][0]
        conflict, _ = w.call("correct", review, "我偏好英文回复。", expected=7)
        self.assertEqual(conflict["error"]["code"], "E_CONFLICT")
        self.assertEqual(w.query("SELECT status FROM facts ORDER BY id"), [("review",), ("active",)])
        changed, _ = w.call("correct", active, "我偏好英文回复。")
        self.assertEqual(w.call("show", changed["new_id"])[0]["status"], "active")
        self.assertEqual(w.call("forget", review)[0]["forgotten_versions"], 3)
        self.assertEqual(w.query("SELECT status,body FROM facts ORDER BY id"), [("deleted", "")] * 3)

    def test_v031_ac09_stable_direct_background_stays_active(self):
        """
        本地蒸馏稳定背景、交互偏好和长期规则，超过复核提示期仍有效。

        @return 无。
        """
        from easy_memory.search import search
        from easy_memory.util import DAY_MS

        cfg, con = self.memory()
        source = self.source()
        source.thread(text="我长期使用 macOS。我偏好中文回复。所有项目提交前必须复核。")
        at = AT + 200 * DAY_MS
        scan(con, cfg, at)
        scan(con, cfg, at + 1)
        result = distill(con, cfg, at + 2, clock=lambda: at + 2)
        self.assertEqual((result["facts_created"], result["provider_calls"]), (3, 0))
        self.assertEqual(self.ws.query("SELECT kind,status,expires_at FROM facts ORDER BY id"),
                         [("preference", "active", None), ("preference", "active", None), ("rule", "active", None)])
        self.assertEqual([row["summary"] for row in search(con, cfg, "macOS", at + 3)["items"]], ["我长期使用 macOS。"])

    def test_v031_ac11_review_requires_independent_confirmation_and_respects_forget(self):
        """
        从同证据重放到新真人确认，核对唯一活动版本、索引、修订和遗忘锁。

        @return 无。
        """
        from easy_memory.facts import unindex_fact
        from easy_memory.validation import validate_candidates
        from easy_memory.models import EvidencePacket

        cfg, con = self.memory()
        source = self.source()
        text = "我偏好使用 durableEditor。"
        run = source.thread(text=text)
        source.message("second-voice", "thread-01", run, AT - 1, text)
        source.message("third-voice", "thread-01", run, AT - 1, text)
        at = AT + 1_300_000
        scan(con, cfg, at)
        scan(con, cfg, at + 1)
        events = [Evidence(f"e{i}", "user", r["excerpt"], r["id"]) for i, r in enumerate(con.execute(
            "SELECT * FROM source_events WHERE role='user' ORDER BY id"), 1)]
        jid, pid = con.execute("SELECT j.id,s.project_id FROM distill_jobs j JOIN sessions s ON j.session_id=s.id").fetchone()
        packet = EvidencePacket("p_fixture", tuple(events))
        first = CandidateFact(Kind.PREFERENCE, text, (events[0],))
        with transaction(con):
            self.assertEqual(insert_candidates(con, pid, jid, (first,), "rule_only", at + 2), 1)
            fid, original = con.execute("SELECT id,public_id FROM facts").fetchone()
            con.execute("UPDATE facts SET status='review' WHERE id=?", (fid,))
            unindex_fact(con, fid)
        revision = con.execute("SELECT revision FROM view_state").fetchone()[0]
        with transaction(con):
            self.assertEqual(insert_candidates(con, pid, jid, (first,), "rule_only", at + 3), 0)
            confirmed = validate_candidates({"facts": [{"kind": "preference", "text": text,
                                                        "evidence_ids": [events[0].id, events[1].id]}]}, packet)
            self.assertEqual(insert_candidates(con, pid, jid, confirmed, "rule_only", at + 4), 1)
        active, = self.ws.query("SELECT id FROM facts WHERE status='active'")
        self.assertEqual(self.ws.query("SELECT status FROM facts ORDER BY id"), [("review",), ("active",)])
        self.assertEqual(self.ws.query("SELECT event_id FROM fact_evidence WHERE fact_id=?", active), [(events[1].event_id,)])
        self.assertEqual(self.ws.query("SELECT rowid FROM facts_fts"), [active])
        self.assertEqual(self.ws.query("SELECT rowid FROM facts_cjk_fts"), [active])
        self.assertIn(("durableeditor",), self.ws.query("SELECT entity FROM fact_entities WHERE fact_id=?", active))
        self.assertGreater(con.execute("SELECT revision FROM view_state").fetchone()[0], revision)
        with transaction(con):
            self.assertEqual(forget_fact(con, original, at + 5)["forgotten_versions"], 2)
            fresh = CandidateFact(Kind.PREFERENCE, text, (events[2],))
            self.assertEqual(insert_candidates(con, pid, jid, (fresh,), "rule_only", at + 6), 0)
        self.assertEqual(self.ws.query("SELECT count(*) FROM facts WHERE status='active'"), [(0,)])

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
