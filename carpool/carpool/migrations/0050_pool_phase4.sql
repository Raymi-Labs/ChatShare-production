CREATE TABLE pool_settings (
  key        TEXT PRIMARY KEY,
  value      TEXT NOT NULL,
  updated_at INTEGER NOT NULL
);

INSERT INTO pool_settings(key, value, updated_at) VALUES
  ('cooling_ttl_seconds',      '600', 0),
  ('max_active_processes',     '6',   0),
  ('warming_timeout_seconds',  '60',  0);

ALTER TABLE accounts ADD COLUMN proc_state TEXT NOT NULL DEFAULT 'idle'
  CHECK(proc_state IN ('idle', 'warming', 'active', 'cooling'));

ALTER TABLE accounts ADD COLUMN proxy_pool_id TEXT REFERENCES proxy_pool(proxy_id);
