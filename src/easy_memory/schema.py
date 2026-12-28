"""
SQLite v1 数据结构和事务化版本迁移。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import sqlite3

from .errors import EmemError

SCHEMA_VERSION = 1
MIGRATIONS = {1: """
CREATE TABLE schema_migrations(
 version INTEGER PRIMARY KEY, applied_at INTEGER NOT NULL);

CREATE TABLE projects(
 id INTEGER PRIMARY KEY, project_key TEXT NOT NULL UNIQUE,
 source TEXT NOT NULL, external_id TEXT NOT NULL, name TEXT NOT NULL,
 root TEXT, enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN(0,1)),
 UNIQUE(source,external_id));

INSERT INTO projects(id,project_key,source,external_id,name)
 VALUES(1,'global','manual','global','global');

CREATE TABLE sessions(
 id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects,
 thread_id TEXT NOT NULL, source_updated INTEGER NOT NULL,
 last_activity INTEGER NOT NULL, observed_at INTEGER NOT NULL,
 digest TEXT NOT NULL, stable INTEGER NOT NULL CHECK(stable>=0),
 state TEXT NOT NULL
   CHECK(state IN('busy','watch','ready','clean','excluded')),
 UNIQUE(project_id,thread_id));

CREATE INDEX pending ON sessions(state,observed_at);

CREATE TABLE source_cursors(
 source TEXT NOT NULL, external_id TEXT NOT NULL,
 high_at INTEGER NOT NULL, high_id TEXT NOT NULL,
 reconciled_at INTEGER NOT NULL, policy_hash TEXT NOT NULL,
 PRIMARY KEY(source,external_id));

CREATE TABLE source_events(
 id INTEGER PRIMARY KEY, session_id INTEGER REFERENCES sessions,
 event_key TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision>0),
 run_id TEXT, ordinal INTEGER, message_id TEXT, provider TEXT,
 role TEXT NOT NULL CHECK(role IN('user','assistant','manual')),
 occurred_at INTEGER NOT NULL, source_updated INTEGER NOT NULL,
 content_hash TEXT NOT NULL, excerpt TEXT,
 current INTEGER NOT NULL CHECK(current IN(0,1)),
 UNIQUE(event_key,revision));

CREATE UNIQUE INDEX current_event ON source_events(event_key)
 WHERE current=1;

CREATE INDEX by_session ON source_events(session_id,current,ordinal);

CREATE TABLE distill_jobs(
 id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL REFERENCES sessions,
 input_hash TEXT NOT NULL UNIQUE, snapshot_hash TEXT NOT NULL,
 state TEXT NOT NULL
   CHECK(state IN('queued','running','done','fallback','obsolete')),
 created_at INTEGER NOT NULL, finished_at INTEGER, reason TEXT);

CREATE INDEX queue ON distill_jobs(state,created_at,id);

CREATE TABLE job_events(
 job_id INTEGER NOT NULL REFERENCES distill_jobs,
 seq INTEGER NOT NULL CHECK(seq BETWEEN 1 AND 12),
 event_id INTEGER NOT NULL REFERENCES source_events,
 PRIMARY KEY(job_id,seq), UNIQUE(job_id,event_id));

CREATE INDEX event_jobs ON job_events(event_id,job_id);

CREATE TABLE facts(
 id INTEGER PRIMARY KEY, public_id TEXT NOT NULL UNIQUE,
 project_id INTEGER NOT NULL REFERENCES projects,
 job_id INTEGER REFERENCES distill_jobs,
 kind TEXT NOT NULL
   CHECK(kind IN('decision','task','preference','incident','rule','note')),
 status TEXT NOT NULL
   CHECK(status IN('candidate','active','review','superseded',
                   'expired','revoked','deleted')),
 origin TEXT NOT NULL
   CHECK(origin IN('manual','rule_only','qoder_cli','openai_compatible')),
 body TEXT NOT NULL, digest TEXT NOT NULL,
 occurred_at INTEGER NOT NULL, valid_from INTEGER NOT NULL,
 valid_to INTEGER, expires_at INTEGER,
 recorded_at INTEGER NOT NULL, retired_at INTEGER,
 supersedes_id INTEGER UNIQUE REFERENCES facts,
 CHECK(valid_to IS NULL OR valid_to>=valid_from),
 CHECK(expires_at IS NULL OR expires_at>valid_from),
 CHECK(retired_at IS NULL OR retired_at>=recorded_at),
 CHECK(supersedes_id IS NULL OR supersedes_id<>id));

CREATE UNIQUE INDEX active_fact ON facts(project_id,digest)
 WHERE status='active';

CREATE INDEX visible ON facts(project_id,status,kind,occurred_at DESC);

CREATE INDEX chronology ON facts(project_id,occurred_at,id);

CREATE TABLE fact_evidence(
 fact_id INTEGER NOT NULL REFERENCES facts,
 event_id INTEGER NOT NULL REFERENCES source_events,
 PRIMARY KEY(fact_id,event_id));

CREATE INDEX reverse_evidence ON fact_evidence(event_id,fact_id);

CREATE TABLE fact_entities(
 fact_id INTEGER NOT NULL REFERENCES facts,
 entity TEXT NOT NULL,
 PRIMARY KEY(fact_id,entity));

CREATE INDEX exact_entity ON fact_entities(entity,fact_id);

CREATE TABLE tombstones(
 project_id INTEGER NOT NULL REFERENCES projects,
 target TEXT NOT NULL CHECK(target IN('event','fact')),
 digest TEXT NOT NULL, created_at INTEGER NOT NULL,
 PRIMARY KEY(project_id,target,digest));

CREATE TABLE usage_ledger(
 id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL UNIQUE REFERENCES distill_jobs,
 provider TEXT NOT NULL, model TEXT NOT NULL,
 started_at INTEGER NOT NULL, ended_at INTEGER,
 state TEXT NOT NULL CHECK(state IN('reserved','settled','unknown')),
 reserved_in INTEGER NOT NULL, reserved_out INTEGER NOT NULL,
 reserved_micro INTEGER NOT NULL,
 used_in INTEGER, used_out INTEGER, used_micro INTEGER, error_code TEXT,
 CHECK(min(reserved_in,reserved_out,reserved_micro)>=0),
 CHECK(state<>'settled' OR
       (used_in IS NOT NULL AND used_out IS NOT NULL
        AND used_micro IS NOT NULL
        AND min(used_in,used_out,used_micro)>=0)));

CREATE INDEX by_period ON usage_ledger(started_at);

CREATE INDEX by_model ON usage_ledger(provider,model,id DESC);

CREATE VIRTUAL TABLE facts_fts
 USING fts5(text,tokenize='trigram');

CREATE VIRTUAL TABLE facts_cjk_fts
 USING fts5(grams,tokenize='unicode61');

CREATE TABLE view_state(
 id INTEGER PRIMARY KEY CHECK(id=1),
 revision INTEGER NOT NULL, rendered INTEGER NOT NULL);

INSERT INTO view_state VALUES(1,0,-1);

INSERT INTO schema_migrations
 VALUES(1,CAST(strftime('%s','now') AS INTEGER)*1000);
"""}


def schema_version(con: sqlite3.Connection) -> int:
    """
    检查已登记的最新版本；尚无迁移表时返回零。

    @param con 记忆库连接。
    @return 最大 schema 版本。
    """
    if con.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='schema_migrations'").fetchone() is None:
        return 0
    return con.execute("SELECT coalesce(max(version),0) FROM schema_migrations").fetchone()[0]


def migrate(con: sqlite3.Connection) -> int:
    """
    逐个执行新版本，脚本的 BEGIN 和 COMMIT 必须在同一次调用。

    @param con 自动提交模式写连接。
    @return 应用后的版本。
    @throws EmemError 前向版本不可写，或 SQLite 不支持所需 FTS。
    @throws sqlite3.Error 脚本失败时回滚当前版本并交给调用方。
    """
    version = schema_version(con)
    if version > SCHEMA_VERSION:
        raise EmemError("E_SCHEMA_VERSION")
    for target in range(version + 1, SCHEMA_VERSION + 1):
        try:
            con.executescript("BEGIN IMMEDIATE;\n" + MIGRATIONS[target] + "\nCOMMIT;")
        except sqlite3.Error as exc:
            if con.in_transaction:
                con.rollback()
            if "fts5" in str(exc).lower() or "tokenizer" in str(exc).lower():
                raise EmemError("E_FTS_UNAVAILABLE") from None
            raise
    return SCHEMA_VERSION
