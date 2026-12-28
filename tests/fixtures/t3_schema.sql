CREATE TABLE projection_projects(
  project_id TEXT PRIMARY KEY, workspace_root TEXT, title TEXT, deleted_at TEXT
);
CREATE TABLE orchestration_v2_projection_threads(
  thread_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, updated_at TEXT NOT NULL,
  deleted_at TEXT, payload_json TEXT NOT NULL
);
CREATE TABLE orchestration_v2_projection_runs(
  run_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, ordinal INTEGER NOT NULL, provider TEXT NOT NULL,
  status TEXT NOT NULL, requested_at TEXT NOT NULL, completed_at TEXT
);
CREATE TABLE orchestration_v2_projection_messages(
  message_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT NOT NULL, role TEXT NOT NULL,
  streaming INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT, payload_json TEXT NOT NULL
);
CREATE TABLE orchestration_v2_projection_subagents(
  child_thread_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, status TEXT NOT NULL
);
CREATE TABLE peer_environment_links(project_id TEXT, remote_url TEXT);
