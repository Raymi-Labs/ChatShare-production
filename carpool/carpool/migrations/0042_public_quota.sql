CREATE TABLE pb_quota_profiles (
 visitor_hash TEXT PRIMARY KEY REFERENCES pb_visitors(visitor_hash),
 registered_at INTEGER NOT NULL,
 first_entered_at INTEGER
);
CREATE TABLE pb_quota_leases (
 lease_id TEXT PRIMARY KEY REFERENCES pb_leases(lease_id),
 visitor_hash TEXT NOT NULL,
 reserved_until INTEGER NOT NULL,
 started_at INTEGER,
 deadline INTEGER,
 document_ok INTEGER NOT NULL DEFAULT 0,
 refunded INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX pb_quota_visitor ON pb_quota_leases(visitor_hash, started_at);
