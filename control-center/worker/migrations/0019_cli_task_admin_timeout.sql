ALTER TABLE cli_tasks ADD COLUMN admin_timeout_minute INTEGER;
ALTER TABLE cli_tasks ADD COLUMN admin_timeout_by TEXT;
ALTER TABLE cli_tasks ADD COLUMN admin_timeout_at INTEGER;
ALTER TABLE cli_tasks ADD COLUMN timeout_change_count INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS cli_task_timeout_changes (
  change_id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  actor_username TEXT NOT NULL,
  actor_role TEXT NOT NULL,
  task_status TEXT NOT NULL,
  from_admin_minute INTEGER,
  to_admin_minute INTEGER,
  from_effective_minute INTEGER NOT NULL,
  to_effective_minute INTEGER NOT NULL,
  elapsed_sec INTEGER,
  created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cli_timeout_changes_task
  ON cli_task_timeout_changes(task_id, change_id);
