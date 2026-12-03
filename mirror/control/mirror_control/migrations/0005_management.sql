CREATE TABLE management_operations (
 operation_id TEXT PRIMARY KEY, actor TEXT NOT NULL, resource TEXT NOT NULL,
 target TEXT NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL,
 fingerprint TEXT NOT NULL, result TEXT NOT NULL, created_at INTEGER NOT NULL,
 before_version TEXT NOT NULL
);
