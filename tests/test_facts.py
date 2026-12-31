"""
验证事实的两条时间轴、证据撤回及遗忘后的重复采集。

@since 2026-12-28
@author Easy Coding With Qoder
"""

from easy_memory.briefs import collect_inputs
from easy_memory.compact import compact
from easy_memory.database import transaction
from easy_memory.distill import distill
from easy_memory.errors import EmemError
from easy_memory.facts import add_fact, apply_retirements, correct_fact, expire_facts, forget_fact, insert_candidates, revoke_evidence
from easy_memory.models import CandidateFact, Evidence, EvidencePacket, Kind, Retirement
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
        """
        完整摘要一致的活动复合事实可追加助手和新真人证据，不创建新版本。

        @return 无。
        """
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
            self.assertEqual(insert_candidates(con, cfg, project, job, (initial,), "rule_only", at + 2), 1)
            for key in ("same-digest:reply", "fresh-task"):
                confirmed = CandidateFact(Kind.TASK, text, (old, proofs[key]))
                self.assertEqual(insert_candidates(con, cfg, project, job, (confirmed,), "rule_only", at + 3), 0)
        self.assertEqual(self.ws.query("SELECT status,body FROM facts"), [("active", text)])
        self.assertCountEqual(self.ws.query("""
            SELECT e.message_id FROM fact_evidence x JOIN source_events e ON e.id=x.event_id
            """), [("same-digest:user",), ("same-digest:reply",), ("fresh-task",)])

    def test_v031_b3_01_mixed_proofs_require_clean_independent_confirmation(self):
        """
        活动复合偏好已消费旧键；本地重新确认只保留清洁且直接支持的新真人证据。

        @return 无。
        """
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
                                                            "evidence_ids": [old.id, fresh.id]}]}, packet, external=False)
                self.assertEqual(confirmed[0].evidence, (old, fresh))
                self.assertEqual(insert_candidates(con, cfg, project, job, confirmed, "rule_only", at + 3), created)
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

    def test_external_preference_binds_only_cited_users_and_review_needs_fresh_confirmation(self):
        """
        用真实 HTTP 绑定引用的真人证据；待审证据不能回灌，最后有效关联撤回后退出召回。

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
        run = source.thread("old-review", text="工作交流通常以中文为主。")
        source.message("second-proof", "old-review", run, AT - 1, "长期用中文沟通更顺畅。")
        source.message("unrelated-ticket", "old-review", run, AT, "请核对票据。")
        at = AT + 1_400_000
        scan(con, local, at)
        scan(con, local, at + 1)
        with HTTPStub() as server:
            def respond(payload):
                """
                同时引用两条真人消息和助手答复，不授权另一条真人消息。

                @param payload 外部蒸馏请求。
                @return 转述偏好及可确认用量。
                """
                pack = json.loads(payload["messages"][1]["content"])
                ids = [e["id"] for e in pack["evidence"] if e["text"] != "请核对票据。"]
                self.assertEqual(len(ids), 3)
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
        old_proofs = [("active", "old-review:user"), ("active", "second-proof")]
        self.assertEqual(w.query(proof_query), old_proofs)
        with transaction(con):
            first_proof = con.execute("SELECT id FROM source_events WHERE message_id='old-review:user'").fetchone()[0]
            revoke_evidence(con, first_proof, at + 2)
            self.assertEqual(w.query(proof_query), old_proofs)
            self.assertEqual(con.execute("SELECT status FROM facts").fetchone()[0], "active")
            con.execute("UPDATE facts SET status='review' WHERE id=?", old)
            unindex_fact(con, old[0])
        confirmed_rows = [("review", "old-review:user"), ("review", "second-proof"),
                          ("active", "new-confirmation:user")]
        cfg = w.configure()
        source.thread("new-confirmation", at=AT + 100, text=text)
        scan(con, cfg, at + 3)
        scan(con, cfg, at + 4)
        self.assertEqual(distill(con, cfg, at + 5, clock=lambda: at + 5)["facts_created"], 1)
        self.assertEqual(w.query(proof_query), confirmed_rows)

        edited = at + 200
        source.update_reply("old-review", at=edited, text="仅助手回复已更新。")
        replay = edited + 1_400_000
        scan(con, cfg, replay)
        scan(con, cfg, replay + 1)
        result = distill(con, cfg, replay + 2, clock=lambda: replay + 2)
        self.assertEqual((result["done"], result["facts_created"]), (1, 0))
        self.assertEqual(w.query(proof_query), confirmed_rows)

        # 已消费的历史关联不能替代最后一条独立确认。
        con.execute("""
            INSERT INTO fact_evidence SELECT f.id,e.id FROM facts f, source_events e
            WHERE f.status='active' AND e.message_id='second-proof'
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
            self.assertEqual(insert_candidates(con, cfg, pid, jid, (first,), "rule_only", at + 2), 1)
            fid, original = con.execute("SELECT id,public_id FROM facts").fetchone()
            con.execute("UPDATE facts SET status='review' WHERE id=?", (fid,))
            unindex_fact(con, fid)
        revision = con.execute("SELECT revision FROM view_state").fetchone()[0]
        with transaction(con):
            self.assertEqual(insert_candidates(con, cfg, pid, jid, (first,), "rule_only", at + 3), 0)
            confirmed = validate_candidates({"facts": [{"kind": "preference", "text": text,
                                                        "evidence_ids": [events[0].id, events[1].id]}]}, packet)
            self.assertEqual(insert_candidates(con, cfg, pid, jid, confirmed, "rule_only", at + 4), 1)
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
            self.assertEqual(insert_candidates(con, cfg, pid, jid, (fresh,), "rule_only", at + 6), 0)
        self.assertEqual(self.ws.query("SELECT count(*) FROM facts WHERE status='active'"), [(0,)])

    def test_external_attachment_to_local_preference_survives_original_revocation(self):
        """
        同摘要跨来源合并关联，按已绑定证据而非事实最初来源重评；最后撤证清索引。

        @return 无。
        """
        from easy_memory.search import search
        from easy_memory.validation import validate_candidates

        cfg, con = self.memory()
        source = self.source()
        text = "我偏好中文回复。"
        source.thread("local-proof", text=text)
        source.thread("external-proof", text="长期沟通使用中文更顺畅。", at=AT + 5)
        at = AT + 1_400_000
        scan(con, cfg, at)
        scan(con, cfg, at + 1)
        jobs = dict(con.execute("SELECT s.thread_id,j.id FROM distill_jobs j JOIN sessions s ON s.id=j.session_id"))
        project = con.execute("SELECT id FROM projects WHERE external_id='fixture-project'").fetchone()[0]
        proofs = {r["message_id"].removesuffix(":user"): Evidence("e1", "user", r["excerpt"], r["id"]) for r in con.execute(
            "SELECT * FROM source_events WHERE role='user'")}
        with transaction(con):
            for label, origin, expected in (("local-proof", "rule_only", 1), ("external-proof", "openai_compatible", 0)):
                packet = EvidencePacket("p_fixture", (proofs[label],))
                candidates = validate_candidates({"facts": [{"kind": "preference", "text": text,
                                                             "evidence_ids": ["e1"]}]}, packet, external=origin != "rule_only")
                self.assertEqual(insert_candidates(con, cfg, project, jobs[label], candidates, origin, at + 2), expected)
            self.assertEqual(con.execute("SELECT count(*) FROM fact_evidence").fetchone()[0], 2)
            revoke_evidence(con, proofs["local-proof"].event_id, at + 3)
        self.assertEqual(self.ws.query("SELECT body,status,origin FROM facts"), [(text, "active", "rule_only")])
        self.assertEqual([row["summary"] for row in search(con, cfg, "中文回复", at + 4)["items"]], [text])
        with transaction(con):
            revoke_evidence(con, proofs["external-proof"].event_id, at + 5)
        self.assertEqual(self.ws.query("SELECT body,status,origin FROM facts"), [(text, "revoked", "rule_only")])
        self.assertEqual(self.ws.query("SELECT count(*) FROM facts_cjk_fts"), [(0,)])
        self.assertEqual(search(con, cfg, "中文回复", at + 6)["items"], [])

    def test_only_manual_preference_successor_consumes_old_key_on_rephrasing(self):
        """
        使用真实纠偏和自动淘汰建立后继差异，验证新 revision 仍受同一旧键治理。

        @return 无。
        """
        cfg, con = self.memory()
        source = self.source()
        labels = ("manual-old", "auto-old", "auto-new", "still-active", "fresh")
        for i, label in enumerate(labels):
            source.thread(label, text=f"长期设置的真人佐证 {i}。", at=AT + i)
        at = AT + 1_400_000
        scan(con, cfg, at)
        scan(con, cfg, at + 1)
        project = con.execute("SELECT id FROM projects WHERE external_id='fixture-project'").fetchone()[0]
        jobs = dict(con.execute("SELECT s.thread_id,j.id FROM distill_jobs j JOIN sessions s ON s.id=j.session_id"))

        def put(text, now, *names):
            """
            将指定当前事件作为已经校验的外部候选写入隔离数据库。

            @param text 新偏好正文。
            @param now 测试统一时钟。
            @param names 本候选明确引用的线程夹具键。
            @return 实际创建事实数。
            """
            events = [con.execute("SELECT id,excerpt FROM source_events WHERE message_id=? AND role='user' AND current=1",
                                  (name + ":user",)).fetchone() for name in names]
            proof = tuple(Evidence(f"e{i}", "user", row["excerpt"], row["id"]) for i, row in enumerate(events, 1))
            return insert_candidates(con, cfg, project, jobs[names[0]], (CandidateFact(Kind.PREFERENCE, text, proof),),
                                     "openai_compatible", now)

        with transaction(con):
            for name, text in zip(labels, ("喜欢默认简短。", "偏好无标题。", "偏好带标题。", "常用终端。")):
                self.assertEqual(put(text, at + 2, name), 1)
            a, b, c, _ = con.execute("SELECT id,public_id FROM facts ORDER BY id").fetchall()
            successor = correct_fact(con, cfg, a["public_id"], "以完整说明为准。", at + 3, kind=Kind.RULE)
            correct_fact(con, cfg, successor["new_id"], "先概述再展开。", at + 4)
            apply_retirements(con, project, (Retirement(b["id"], c["id"]),), at + 5)
            self.assertEqual(put("回复只给精炼结论。", at + 6, "manual-old"), 0)
            self.assertEqual(put("改用不带章节标题的写法。", at + 6, "auto-old"), 1)
            self.assertEqual(put("日常操作优先终端。", at + 6, "still-active"), 1)

        source.update("manual-old", at=AT + 50, text="同一条旧消息的自然改写。")
        scan(con, cfg, at + 7)
        with transaction(con):
            self.assertEqual(put("旧来源变更后仍不得回灌。", at + 8, "manual-old"), 0)
            self.assertEqual(put("独立真人确认写清结论。", at + 8, "manual-old", "fresh"), 1)
        self.assertEqual(self.ws.query("""
            SELECT e.message_id FROM facts f JOIN fact_evidence x ON x.fact_id=f.id JOIN source_events e ON e.id=x.event_id
            WHERE f.body='独立真人确认写清结论。'
            """), [("fresh:user",)])
        self.assertEqual(self.ws.query("SELECT old_id,replaced_by FROM fact_retirements"), [(b["id"], c["id"])])
        self.assertEqual(self.ws.query("SELECT origin,kind FROM facts WHERE supersedes_id=?", (a["id"],)), [("manual", "rule")])

    def test_manual_add_and_correct_use_the_same_1200_byte_limit(self):
        """
        人工新增和纠偏均接受完整 1200 字节，超一字节失败且不变更旧事实。

        @return 无。
        """
        self.memory()
        w = self.ws
        text = "核" * 398 + "\U00020000xy"
        self.assertEqual(len(text.encode()), 1200)
        first = w.call("add", text, "--global", "--kind", "note")[0]["public_id"]
        for args in (("add", text + "x", "--global", "--kind", "note"), ("correct", first, text + "x")):
            self.assertEqual(w.call(*args, expected=2)[0]["error"]["code"], "E_USAGE")
        self.assertEqual(w.call("show", first)[0]["body"], text)
        revised = text[:-1] + "z"
        second = w.call("correct", first, revised)[0]["new_id"]
        self.assertEqual(w.call("show", second)[0]["body"], revised)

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

    def _assert_refill_after_ageing(self, *, window: bool, automatic: bool, keep_input: bool = False) -> None:
        """
        生成双层正式正文后令事实自然老化，不借助 compact 或 render 就补入新事实。

        @param window 是否通过 21 天窗口老化；否则使用显式到期。
        @param automatic 是否通过真实扫描及蒸馏补录。
        @param keep_input 是否保留另一条未老化的输入作为对照。
        @return 无。
        """
        cfg, con = self.memory()
        source = self.source()
        scan(con, cfg, AT)
        project = con.execute("SELECT * FROM projects WHERE external_id='fixture-project'").fetchone()
        pid = project["id"]
        cutoff = AT + (21 * 86_400_000 + 1 if window else 86_400_000)
        kind = Kind.NOTE if window else Kind.RULE
        with transaction(con):
            add_fact(con, cfg, project, kind, "已经储存到旧正式正文的记录。", AT, None if window else cutoff)
            if keep_input:
                add_fact(con, cfg, project, Kind.RULE, "仍然有效的独立长期规则。", AT)
        report = compact(con, cfg, AT, force=True, clock=lambda: AT)
        self.assertEqual(report["refreshed"], 2)
        sql = "SELECT * FROM briefs ORDER BY project_id"
        saved = self.ws.query(sql)
        self.assertTrue(all(item.has_input == keep_input for item in collect_inputs(con, cfg, cutoff).values()))

        if automatic:
            source.thread("refill", text="发布必须核对新增事实。", at=cutoff - 1_300_000)
            scan(con, cfg, cutoff)
            scan(con, cfg, cutoff + 1)
            self.assertEqual(distill(con, cfg, cutoff + 2, clock=lambda: cutoff + 2)["facts_created"], 1)
        else:
            with transaction(con):
                add_fact(con, cfg, project, Kind.RULE, "人工新增事实。", cutoff)
        inputs = collect_inputs(con, cfg, cutoff + 2)
        self.assertEqual(len(inputs[pid].facts), 2 if keep_input else 1)
        self.assertTrue(all(item.has_input for item in inputs.values()))
        if keep_input:
            self.assertEqual(self.ws.query(sql), saved)
            self.assertTrue(all(item.formal for item in inputs.values()))
        else:
            self.assertEqual(self.ws.query("SELECT brief_json,pending_global FROM briefs ORDER BY project_id"), [(None, 0), (None, 0)])
            self.assertTrue(all(item.body is None for item in inputs.values()))

    def test_add_does_not_revive_formal_brief_after_expiry(self):
        """
        人工补录不能复活因最后一条事实到期失效的正文。

        @return 无。
        """
        self._assert_refill_after_ageing(window=False, automatic=False)

    def test_add_does_not_revive_formal_brief_after_window(self):
        """
        人工补录不能复活因最后一条事实跨窗产生的旧正文。

        @return 无。
        """
        self._assert_refill_after_ageing(window=True, automatic=False)

    def test_distill_does_not_revive_formal_brief_after_expiry(self):
        """
        蒸馏提交新活动事实时，先清除到期归零的两级正文。

        @return 无。
        """
        self._assert_refill_after_ageing(window=False, automatic=True)

    def test_distill_does_not_revive_formal_brief_after_window(self):
        """
        蒸馏提交新活动事实时，同样清除滚动窗口归零的两级正文。

        @return 无。
        """
        self._assert_refill_after_ageing(window=True, automatic=True)

    def test_add_keeps_formal_briefs_when_one_input_expires(self):
        """
        只有一条输入到期时，人工补录不清空仍可读的两级正式正文。

        @return 无。
        """
        self._assert_refill_after_ageing(window=False, automatic=False, keep_input=True)

    def test_distill_keeps_formal_briefs_when_one_input_leaves_window(self):
        """
        仅部分输入跨出窗口时，蒸馏补录保留两级正式正文及生成时间。

        @return 无。
        """
        self._assert_refill_after_ageing(window=True, automatic=True, keep_input=True)

    def test_natural_expiration_keeps_formal_briefs_until_old_source_is_revoked(self):
        """
        已到期事实从有效输入移出，但其直接证据编辑仍须使保留中的两级正文失效。

        @return 无。
        """
        cfg, con = self.memory()
        source = self.source()
        source.thread(text="发布必须留存即将到期的检查记录。")
        at = AT + 1_300_000
        scan(con, cfg, at)
        scan(con, cfg, at + 1)
        distill(con, cfg, at + 2, clock=lambda: at + 2)
        pid, = self.ws.query("SELECT project_id FROM facts")[0]
        project = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        con.execute("UPDATE facts SET expires_at=?", (at + 4,))
        add_fact(con, cfg, project, Kind.RULE, "持续有效的独立规则。", at + 2)
        compact(con, cfg, at + 3, force=True, clock=lambda: at + 3)
        saved = self.ws.query("SELECT * FROM briefs ORDER BY project_id")
        with transaction(con):
            self.assertEqual(expire_facts(con, at + 4), 1)
        item = collect_inputs(con, cfg, at + 4)[pid]
        self.assertEqual([f["body"] for f in item.facts], ["持续有效的独立规则。"])
        self.assertIn("即将到期的检查记录", item.body["architecture"])
        self.assertEqual(self.ws.query("SELECT * FROM briefs ORDER BY project_id"), saved)
        source.update("thread-01", at=AT + 1, text="已编辑曾作为直接证据的源文本。")
        scan(con, cfg, at + 5)
        self.assertEqual(self.ws.query("SELECT status FROM facts ORDER BY id"), [("expired",), ("active",)])
        self.assertEqual(self.ws.query("SELECT brief_json FROM briefs ORDER BY project_id"), [(None,), (None,)])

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
            insert_candidates(con, cfg, project, task, (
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
