CREATE TABLE IF NOT EXISTS cli_tasks (
  task_id TEXT PRIMARY KEY,
  version_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  task_name TEXT NOT NULL,
  pool TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('queued','staging','running','cancelling','passed','failed','timed_out','cancelled')),
  nnodes INTEGER NOT NULL,
  ngpus_per_node INTEGER NOT NULL,
  timeout_minute INTEGER NOT NULL,
  image_ref TEXT NOT NULL,
  image_digest TEXT NOT NULL,
  gitea_repo TEXT NOT NULL,
  git_ref TEXT NOT NULL,
  git_commit TEXT NOT NULL,
  commands_json TEXT NOT NULL,
  env_json TEXT NOT NULL DEFAULT '{}',
  allocated_nodes_json TEXT NOT NULL DEFAULT '[]',
  exit_codes_json TEXT NOT NULL DEFAULT '{}',
  result_dir TEXT,
  stage_timings_json TEXT NOT NULL DEFAULT '{}',
  queue_priority INTEGER NOT NULL,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  started_at INTEGER,
  finished_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_cli_tasks_queue ON cli_tasks(status, queue_priority, created_at, task_id);
CREATE INDEX IF NOT EXISTS idx_cli_tasks_user_status ON cli_tasks(user_id, status);
CREATE INDEX IF NOT EXISTS idx_cli_tasks_pool_status ON cli_tasks(pool, status, queue_priority);
CREATE INDEX IF NOT EXISTS idx_cli_tasks_version ON cli_tasks(version_id, created_at DESC);
