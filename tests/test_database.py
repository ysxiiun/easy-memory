"""
用真实 SQLite 与两个进程验证迁移、功能及单写锁。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import sqlite3
import subprocess
import sys
from contextlib import closing
from unittest.mock import patch

from easy_memory.briefs import collect_inputs
from easy_memory.compact import _build_packet
from easy_memory.config import init_home
from easy_memory.database import check_features, connect_read, connect_write, transaction
from easy_memory.distillers import make_distiller
from easy_memory.errors import EmemError
from easy_memory.facts import add_fact
from easy_memory.locking import writer_lock
from easy_memory.models import Kind
from easy_memory.schema import MIGRATIONS, migrate
from tests.support import AT, IsolatedTest


class DatabaseTest(IsolatedTest):

    """
    检查 SQLite 事务、一致读取和命令级互斥。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def test_three_migrations_and_actual_features(self):
        """
        应用全部三次迁移，重复应用不增加记录，并核验双全文索引与 FK。

        @return 无。
        """
        config, con = self.memory()
        self.assertEqual(migrate(con), 3)
        self.assertEqual([tuple(r) for r in con.execute("SELECT version FROM schema_migrations")], [(1,), (2,), (3,)])
        self.assertEqual(con.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(con.execute("PRAGMA trusted_schema").fetchone()[0], 0)
        self.assertTrue(all(check_features()[feature] for feature in ("trigram", "unicode61", "json")))
        with self.assertRaises(sqlite3.IntegrityError), transaction(con):
            con.execute("INSERT INTO tombstones VALUES(9999,'fact','unused',?)", (AT,))
        self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
        with transaction(con):
            add_fact(con, config, con.execute("SELECT * FROM projects WHERE id=1").fetchone(), Kind.RULE,
                     "发布规则 use_flags", AT)
        with closing(connect_read(config.db)) as read:
            self.assertEqual(read.execute("SELECT count(*) FROM facts_fts WHERE facts_fts MATCH 'use_flags'").fetchone()[0], 1)
            self.assertEqual(read.execute("SELECT count(*) FROM facts_cjk_fts WHERE facts_cjk_fts MATCH '发布'").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                read.execute("DELETE FROM facts")

    def test_broken_migration_rolls_back_and_future_version_is_denied(self):
        """
        人工制造迁移尾部失败，不保留任何部分 schema。

        @return 无。
        """
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as con:
            with patch.dict(MIGRATIONS, {1: MIGRATIONS[1] + "CREATE TABL broken;"}):
                with self.assertRaises(sqlite3.Error):
                    migrate(con)
            self.assertEqual(con.execute("SELECT name FROM sqlite_schema").fetchall(), [])
            self.assertEqual(migrate(con), 3)
        config, con = self.memory()
        con.execute("INSERT INTO schema_migrations VALUES(4,?)", (AT,))
        for opener in (connect_read, connect_write):
            with self.assertRaises(EmemError) as caught:
                opener(config.db)
            self.assertEqual(caught.exception.code, "E_SCHEMA_VERSION")
        before = self.ws.snapshot()
        for args in (("init",), ("brief",), ("render",), ("compact", "--dry-run"), ("scan", "--dry-run")):
            self.assertEqual(self.ws.call(*args, expected=3)[0]["error"]["code"], "E_SCHEMA_VERSION")
        self.assertEqual(self.ws.snapshot(), before)

    def legacy_database(self):
        """
        从真实 v1 脚本创建持久库，并用独立 SQL 写入各类旧记录。

        @return 旧连接及需逐字段保留的表投影。
        """
        w = self.ws
        init_home(w.home)
        w.configure()
        con = self.enterContext(closing(sqlite3.connect(w.db, isolation_level=None)))
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript("BEGIN IMMEDIATE;\n" + MIGRATIONS[1] + "\nCOMMIT;")
        con.execute("INSERT INTO projects VALUES(42,'p_legacy','t3_sqlite','fixture-project','历史工程',?,1)", (str(w.project),))
        con.execute("INSERT INTO sessions VALUES(8,42,'thread-old',?,?,?,'snapshot',2,'ready')", (AT, AT, AT))
        con.execute("INSERT INTO source_cursors VALUES('t3_sqlite','fixture-project',?,'thread-old',?,'legacy-policy')", (AT, AT))
        con.execute("INSERT INTO source_events VALUES(9,8,'old-event',1,'old-run',1,'old-message','codex','user',?,?,'content','发布规则 use_flags',1)", (AT, AT))
        for i, state in enumerate(("reserved", "settled", "unknown"), 1):
            error = {"settled": "project_not_authorized", "unknown": "E_PROVIDER_TIMEOUT"}.get(state)
            con.execute("INSERT INTO distill_jobs VALUES(?,8,?,'snapshot',?,?,?,?)",
                        (i, f"legacy-input-{i}", "running" if i == 1 else "fallback", AT, None if i == 1 else AT + 1, error))
            con.execute("INSERT INTO job_events VALUES(?,1,9)", (i,))
            used = (42, 7, 1) if state == "settled" else (None, None, None)
            con.execute("INSERT INTO usage_ledger VALUES(?,?,'openai_compatible','fixture-model',?,?,?,88,64,2,?,?,?,?)",
                        (i * 10, i, AT, None if i == 1 else AT + 1, state, *used, error))
        con.execute("INSERT INTO facts VALUES(19,'f_legacy',42,2,'rule','active','rule_only','发布规则 use_flags','fact-digest',?,?,NULL,NULL,?,NULL,NULL)",
                    (AT, AT, AT))
        con.executescript("""
            INSERT INTO fact_evidence VALUES(19,9);
            INSERT INTO fact_entities VALUES(19,'use_flags');
            INSERT INTO facts_fts VALUES('发布规则 use_flags');
            INSERT INTO facts_cjk_fts VALUES('发布 布规 规则');
            UPDATE facts_fts SET rowid=19 WHERE rowid=1;
            UPDATE facts_cjk_fts SET rowid=19 WHERE rowid=1;
            INSERT INTO tombstones VALUES(42,'event','prior-event',1767225600000);
        """)
        tables = ("projects", "sessions", "source_cursors", "source_events", "distill_jobs", "job_events", "facts",
                  "fact_evidence", "fact_entities", "tombstones")
        preserved = [f"SELECT * FROM {table} ORDER BY 1,2" for table in tables]
        preserved += ["SELECT rowid,* FROM facts_fts", "SELECT rowid,* FROM facts_cjk_fts",
                      "SELECT id,job_id,provider,model,started_at,ended_at,state,reserved_in,reserved_out,reserved_micro,"
                      "used_in,used_out,used_micro,error_code FROM usage_ledger ORDER BY id"]
        return con, {sql: con.execute(sql).fetchall() for sql in preserved}

    def test_real_v1_reads_and_previews_then_first_write_preserves_legacy_rows(self):
        """
        查询和预演读原库，首次正常写入升级并保留所有 v1 记录与历史审计。

        @return 无。
        """
        w = self.ws
        _, preserved = self.legacy_database()
        w.configure(distill={"provider": "openai_compatible", "openai_compatible": {
            "base_url": "http://127.0.0.1:1/v1", "model": "fixture-model", "distill_fallback_model": "other",
            "compact_fallback_model": "other-compact"}})
        self.source().thread("thread-old")
        old_l0 = w.home / "rules/L0.md"
        old_l0.write_text("旧提醒\n", encoding="utf-8")
        before = w.snapshot()
        brief = w.call("brief", "--project", "p_legacy")[0]
        self.assertEqual((brief["state"], brief["new_active"], brief["migration_required"]), ("pending", 1, True))
        plan = w.call("compact", "--dry-run", "--project", "p_legacy")[0]
        self.assertTrue(plan["migration_required"])
        self.assertEqual((plan["due"], plan["items"][0]["trigger"], plan["items"][0]["new_active"]), (2, "interval", 1))
        self.assertTrue(w.call("scan", "--dry-run")[0]["dry_run"])
        self.assertTrue(w.call("distill", "--dry-run")[0]["dry_run"])
        self.assertEqual((brief["model_fallbacks"], w.call("status")[0]["model_fallbacks"]), ([], []))
        self.assertEqual(w.call("search", "发布")[0]["items"][0]["public_id"], "f_legacy")
        self.assertIsNone(w.call("show", "f_legacy")[0]["replaced_by"])
        self.assertEqual(w.snapshot(), before)
        w.call("render")
        self.assertEqual(w.call("init")[0]["schema_version"], 3)
        with closing(connect_write(w.db)) as con:
            self.assertEqual(migrate(con), 3)
        self.assertEqual(w.query("SELECT version FROM schema_migrations ORDER BY version"), [(1,), (2,), (3,)])
        for query, rows in preserved.items():
            self.assertEqual(w.query(query), rows, query)
        self.assertEqual(w.query("SELECT compact_project_id,compact_key FROM usage_ledger"), [(None, None)] * 3)
        self.assertEqual(w.query("PRAGMA foreign_key_check"), [])
        self.assertEqual(w.call("status")[0]["fallback_reasons"], {"project_not_authorized": 1, "E_PROVIDER_TIMEOUT": 1})
        self.assertEqual(len(old_l0.read_bytes()), 576)

    def test_all_v2_failure_boundaries_leave_v1_unchanged(self):
        """
        复制账本和重命名前后注入 SQL 故障，不暴露半迁移而且可重试。

        @return 无。
        """
        con, preserved = self.legacy_database()
        v2 = MIGRATIONS[2]
        before = tuple(con.iterdump())
        for boundary in ("INSERT INTO usage_ledger_v2(", "DROP TABLE usage_ledger;",
                         "ALTER TABLE usage_ledger_v2", "UPDATE view_state SET", ""):
            index = v2.index(boundary) if boundary else len(v2)
            failing = v2[:index] + "CREATE TABL deliberately_broken;\n" + v2[index:]
            with self.subTest(boundary=boundary), patch.dict(MIGRATIONS, {2: failing}):
                with self.assertRaises(sqlite3.Error):
                    migrate(con)
                self.assertFalse(con.in_transaction)
                self.assertEqual(tuple(con.iterdump()), before)
        self.assertEqual(migrate(con), 3)
        self.assertEqual(self.ws.query("SELECT revision,rendered FROM view_state"), [(1, -1)])
        for query, rows in preserved.items():
            self.assertEqual(self.ws.query(query), rows, query)

    def test_real_v2_preview_replay_and_atomic_v3_migration(self):
        """
        v2 预演仍检查已有归并账本；注入 v3 失败后旧库原样可读，重试保留数据和状态。

        @return 无。
        """
        w = self.ws
        con, preserved = self.legacy_database()
        con.row_factory = sqlite3.Row
        con.executescript("BEGIN IMMEDIATE;\n" + MIGRATIONS[2] + "\nCOMMIT;")
        cfg = w.configure(distill={"provider": "openai_compatible", "openai_compatible": {
            "base_url": "http://127.0.0.1:1/v1", "model": "fixture-model", "compact_fallback_model": "B"}})
        provider = make_distiller(cfg, model="fixture-model")
        item = collect_inputs(con, cfg, AT + 1)[42]
        plan = _build_packet(con, item, [], provider, cfg, set())
        self.assertIsNone(plan.reason)
        con.execute("""
            INSERT INTO usage_ledger(id,compact_project_id,compact_key,provider,model,started_at,ended_at,
                                     state,reserved_in,reserved_out,reserved_micro,error_code)
            VALUES(65,42,?,'openai_compatible','fixture-model',?,?,'unknown',40,10,2,'E_PROVIDER_TIMEOUT')
            """, (plan.key, AT, AT + 1))
        body = '{"position":"合成旧简报","architecture":"保留架构","deliverables":"保留产出","open_items":"无"}'
        con.execute("INSERT INTO briefs(project_id,brief_json,source_hash,generated_at,provider,mode) "
                    "VALUES(42,?,?,?,'rule_only','local')", (body, item.source_hash, AT))
        con.execute("INSERT INTO brief_baseline VALUES(42,19)")
        con.execute("UPDATE view_state SET revision=17,rendered=13")
        keep = ("SELECT * FROM usage_ledger ORDER BY id", "SELECT * FROM briefs", "SELECT * FROM brief_baseline",
                "SELECT * FROM fact_retirements", "SELECT * FROM view_state", *list(preserved)[:-1])
        expected = {sql: w.query(sql) for sql in keep}
        before = w.snapshot()
        self.assertEqual(w.call("status")[0]["schema_version"], 2)
        self.assertEqual(w.call("status")[0]["model_fallbacks"], [])
        self.assertEqual(w.call("brief")[0]["model_fallbacks"], [])
        self.assertTrue(w.call("distill", "--dry-run")[0]["dry_run"])
        preview = w.call("compact", "--project", "p_legacy", "--force", "--dry-run")[0]
        self.assertEqual(preview["items"][0]["reason"], "interrupted_request")
        self.assertEqual(w.snapshot(), before)

        migration = MIGRATIONS[3]
        for marker in ("INSERT INTO usage_ledger_v3", "DROP TABLE usage_ledger", "CREATE TABLE model_fallbacks", ""):
            at = migration.index(marker) if marker else len(migration)
            broken = migration[:at] + "CREATE TABL bad_fixture;\n" + migration[at:]
            with self.subTest(marker=marker), writer_lock(w.home), patch.dict(MIGRATIONS, {3: broken}):
                with self.assertRaises(EmemError) as error:
                    connect_write(w.db)
                self.assertEqual(error.exception.code, "E_STORAGE")
                self.assertEqual(w.snapshot(), before)
        with writer_lock(w.home), closing(connect_write(w.db)) as latest:
            self.assertEqual(migrate(latest), 3)
            self.assertEqual(latest.execute("PRAGMA foreign_key_check").fetchall(), [])
        for sql, rows in expected.items():
            self.assertEqual(w.query(sql), rows, sql)
        self.assertEqual(w.query("SELECT version FROM schema_migrations ORDER BY version"), [(1,), (2,), (3,)])
        self.assertEqual(w.query("SELECT * FROM model_fallbacks"), [])

    def test_real_lock_contention_allows_readers(self):
        """
        保持第一写进程锁和未提交事务，第二写进程忙而读取仍可完成。

        @return 无。
        """
        w = self.ws
        w.call("init")
        fact = w.call("add", "发布前统一校验", "--kind", "rule", "--global")[0]["public_id"]
        code = ("import sys; from pathlib import Path; from easy_memory.locking import writer_lock; "
                "from easy_memory.database import connect_write,transaction; "
                "p=Path(sys.argv[1]); exec(\"with writer_lock(p), transaction(connect_write(p / 'db/memory.sqlite')):\\n"
                " print('locked',flush=True)\\n sys.stdin.readline()\")")
        with subprocess.Popen([sys.executable, "-B", "-c", code, str(w.home)], cwd=w.root, env=w.env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as holder:
            try:
                self.assertEqual(holder.stdout.readline(), b"locked\n")
                failure = w.call("correct", fact, "不能写入", expected=5)[0]
                self.assertEqual(failure["error"]["code"], "E_BUSY")
                self.assertEqual(w.call("compact", "--force", expected=5)[0]["error"]["code"], "E_BUSY")
                self.assertEqual(w.call("brief")[0]["new_active"], 1)
                self.assertEqual(w.call("compact", "--dry-run")[0]["items"][0]["trigger"], "changed")
                self.assertEqual(w.call("search", "发布")[0]["items"][0]["public_id"], fact)
            finally:
                holder.communicate(b"release\n", timeout=5)
        self.assertEqual(holder.returncode, 0)
        self.assertEqual(w.query("SELECT count(*) FROM facts"), [(1,)])
