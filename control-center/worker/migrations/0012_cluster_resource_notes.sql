-- Free-form admin remarks on cluster resources (pool / node / device group).
-- Independent of the published configuration: editing a note never creates a revision.
CREATE TABLE cluster_resource_notes (
  target_key TEXT PRIMARY KEY,
  note TEXT NOT NULL,
  updated_by TEXT NOT NULL,
  updated_at INTEGER NOT NULL
);
