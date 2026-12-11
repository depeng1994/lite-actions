ALTER TABLE host_runtime_states ADD COLUMN scheduling_mode TEXT;
ALTER TABLE host_runtime_states ADD COLUMN active_qrun_jobs INTEGER;
ALTER TABLE workers ADD COLUMN state_synced_rev INTEGER NOT NULL DEFAULT 0;
