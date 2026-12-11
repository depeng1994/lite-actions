ALTER TABLE cli_tasks ADD COLUMN assets_group TEXT;
CREATE INDEX idx_cli_tasks_timings ON cli_tasks(pool, assets_group, finished_at DESC, created_at DESC);
