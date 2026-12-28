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

from easy_memory.database import check_features, connect_read, connect_write, transaction
from easy_memory.errors import EmemError
from easy_memory.facts import add_fact
from easy_memory.models import Kind
from easy_memory.schema import MIGRATIONS, migrate
from tests.support import AT, IsolatedTest


class DatabaseTest(IsolatedTest):

    """
    检查 SQLite 事务、一致读取和命令级互斥。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def test_two_migrations_and_actual_features(self):
        """
        重复应用 v1 不增加记录，并核验双全文索引与 FK。

        @return 无。
        """
        config, con = self.memory()
        self.assertEqual(migrate(con), 1)
        self.assertEqual([tuple(r) for r in con.execute("SELECT version FROM schema_migrations")], [(1,)])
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
            self.assertEqual(migrate(con), 1)
        config, con = self.memory()
        con.execute("INSERT INTO schema_migrations VALUES(2,?)", (AT,))
        for opener in (connect_read, connect_write):
            with self.assertRaises(EmemError) as caught:
                opener(config.db)
            self.assertEqual(caught.exception.code, "E_SCHEMA_VERSION")
        before = self.ws.snapshot()
        self.assertEqual(self.ws.call("init", expected=3)[0]["error"]["code"], "E_SCHEMA_VERSION")
        self.assertEqual(self.ws.snapshot(), before)

    def test_real_lock_contention_allows_readers(self):
        """
        保持第一写进程锁和未提交事务，第二写进程忙而读取仍可完成。

        @return 无。
        """
        w = self.ws
        w.call("init")
        fact = w.call("add", "发布前统一校验", "--global")[0]["public_id"]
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
                self.assertEqual(w.call("search", "发布")[0]["items"][0]["public_id"], fact)
            finally:
                holder.communicate(b"release\n", timeout=5)
        self.assertEqual(holder.returncode, 0)
        self.assertEqual(w.query("SELECT count(*) FROM facts"), [(1,)])
