-- Admin remarks per pool/node/device group; independent of published config revisions (who/when is in audit_logs).
CREATE TABLE cluster_resource_notes (target_key TEXT PRIMARY KEY, note TEXT NOT NULL);
