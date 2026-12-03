-- Reserved after review-fix 0014/0015. Additive: old workers remain readable.
CREATE TABLE log_events (
 id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL,
 trace_id TEXT NOT NULL DEFAULT '', request_id TEXT NOT NULL DEFAULT '',
 source TEXT NOT NULL, category TEXT NOT NULL, event TEXT NOT NULL, ok INTEGER NOT NULL,
 error_class TEXT NOT NULL DEFAULT '', error_raw TEXT NOT NULL DEFAULT '',
 email TEXT NOT NULL DEFAULT '', ip TEXT NOT NULL DEFAULT '', account_id TEXT NOT NULL DEFAULT '',
 seat TEXT NOT NULL DEFAULT '', slot_id TEXT NOT NULL DEFAULT '', method TEXT NOT NULL DEFAULT '',
 path TEXT NOT NULL DEFAULT '', status INTEGER NOT NULL DEFAULT 0,
 upstream_status INTEGER NOT NULL DEFAULT 0, duration_ms INTEGER NOT NULL DEFAULT 0,
 detail TEXT NOT NULL DEFAULT '', seq INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX idx_log_at ON log_events(at DESC, id DESC);
CREATE INDEX idx_log_trace ON log_events(trace_id, id);
CREATE INDEX idx_log_request ON log_events(request_id);
CREATE INDEX idx_log_bad ON log_events(ok, at DESC);
CREATE INDEX idx_log_class ON log_events(error_class, at DESC);
CREATE INDEX idx_log_account ON log_events(account_id, at DESC);
CREATE INDEX idx_log_email ON log_events(email, at DESC);
CREATE INDEX idx_log_category ON log_events(category, at DESC);
CREATE INDEX idx_log_slow ON log_events(duration_ms DESC, at DESC);
CREATE TABLE log_spans (
 id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, trace_id TEXT NOT NULL,
 seq INTEGER NOT NULL, hop TEXT NOT NULL, phase TEXT NOT NULL,
 status INTEGER NOT NULL DEFAULT 0, duration_ms INTEGER NOT NULL DEFAULT 0,
 error_class TEXT NOT NULL DEFAULT '', error_raw TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX idx_span_trace ON log_spans(trace_id, seq);
CREATE TABLE log_rollup_1m (
 bucket INTEGER NOT NULL, source TEXT NOT NULL, category TEXT NOT NULL,
 error_class TEXT NOT NULL DEFAULT '', n INTEGER NOT NULL, fail_n INTEGER NOT NULL,
 total_ms INTEGER NOT NULL, max_ms INTEGER NOT NULL, histogram TEXT NOT NULL DEFAULT '{}',
 PRIMARY KEY(bucket, source, category, error_class)
);
CREATE TABLE log_rollup_1h (
 bucket INTEGER NOT NULL, source TEXT NOT NULL, category TEXT NOT NULL,
 error_class TEXT NOT NULL DEFAULT '', n INTEGER NOT NULL, fail_n INTEGER NOT NULL,
 total_ms INTEGER NOT NULL, max_ms INTEGER NOT NULL, histogram TEXT NOT NULL DEFAULT '{}',
 PRIMARY KEY(bucket, source, category, error_class)
);
CREATE TABLE jobs (
 job_id TEXT PRIMARY KEY, kind TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
 created_by TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL,
 started_at INTEGER NOT NULL DEFAULT 0, finished_at INTEGER NOT NULL DEFAULT 0,
 lease_owner TEXT NOT NULL DEFAULT '', lease_until INTEGER NOT NULL DEFAULT 0,
 attempts INTEGER NOT NULL DEFAULT 0, cancel_requested INTEGER NOT NULL DEFAULT 0,
 total INTEGER NOT NULL DEFAULT 0, done INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0,
 detail TEXT NOT NULL DEFAULT '', payload_json TEXT NOT NULL DEFAULT '{}', retry_of TEXT NOT NULL DEFAULT ''
);
CREATE INDEX idx_jobs_state ON jobs(state, created_at);
CREATE TABLE job_items (
 job_id TEXT NOT NULL REFERENCES jobs(job_id), idx INTEGER NOT NULL, ref TEXT NOT NULL DEFAULT '',
 state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
 detail TEXT NOT NULL DEFAULT '', updated_at INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(job_id, idx)
);
CREATE TABLE saved_views (
 id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id TEXT NOT NULL, page TEXT NOT NULL,
 name TEXT NOT NULL, query_json TEXT NOT NULL DEFAULT '{}', created_at INTEGER NOT NULL,
 UNIQUE(admin_id, page, name)
);
CREATE TABLE admin_settings (
 admin_id TEXT NOT NULL, key TEXT NOT NULL, value_json TEXT NOT NULL, updated_at INTEGER NOT NULL,
 PRIMARY KEY(admin_id, key)
);
ALTER TABLE admins ADD COLUMN role TEXT NOT NULL DEFAULT 'owner';
ALTER TABLE admin_sessions ADD COLUMN absolute_expires_at INTEGER NOT NULL DEFAULT 0;
ALTER TABLE admin_sessions ADD COLUMN csrf_secret TEXT NOT NULL DEFAULT '';
UPDATE admin_sessions SET absolute_expires_at=expires_at,
 expires_at=MIN(expires_at,last_seen+43200);
ALTER TABLE accounts ADD COLUMN revision INTEGER NOT NULL DEFAULT 0;
ALTER TABLE accounts ADD COLUMN maintenance_until INTEGER NOT NULL DEFAULT 0;
ALTER TABLE accounts ADD COLUMN tags TEXT NOT NULL DEFAULT '[]';
ALTER TABLE accounts ADD COLUMN updated_at INTEGER NOT NULL DEFAULT 0;
UPDATE accounts SET revision=serving_revision, updated_at=created_at;
ALTER TABLE account_health ADD COLUMN business_state TEXT NOT NULL DEFAULT '';
ALTER TABLE account_health ADD COLUMN candy_state TEXT NOT NULL DEFAULT '';
ALTER TABLE account_health ADD COLUMN candy_answer TEXT NOT NULL DEFAULT '';
ALTER TABLE account_health ADD COLUMN candy_detail TEXT NOT NULL DEFAULT '';
ALTER TABLE account_health ADD COLUMN candy_at INTEGER NOT NULL DEFAULT 0;
ALTER TABLE account_health ADD COLUMN identity_state TEXT NOT NULL DEFAULT '';
ALTER TABLE account_health ADD COLUMN identity_detail TEXT NOT NULL DEFAULT '';
ALTER TABLE account_health ADD COLUMN tier_state TEXT NOT NULL DEFAULT '';
ALTER TABLE account_health ADD COLUMN plan_seen TEXT NOT NULL DEFAULT '';
ALTER TABLE account_health ADD COLUMN impact_seats INTEGER NOT NULL DEFAULT 0;
ALTER TABLE account_health ADD COLUMN bad_since INTEGER NOT NULL DEFAULT 0;
ALTER TABLE account_health_events ADD COLUMN business_state TEXT NOT NULL DEFAULT '';
ALTER TABLE account_health_events ADD COLUMN candy_state TEXT NOT NULL DEFAULT '';
ALTER TABLE account_health_events ADD COLUMN candy_answer TEXT NOT NULL DEFAULT '';
ALTER TABLE account_health_events ADD COLUMN impact_seats INTEGER NOT NULL DEFAULT 0;
ALTER TABLE ops_queue ADD COLUMN dedupe_key TEXT NOT NULL DEFAULT '';
ALTER TABLE ops_queue ADD COLUMN impact_seats INTEGER NOT NULL DEFAULT 0;
ALTER TABLE ops_queue ADD COLUMN priority INTEGER NOT NULL DEFAULT 0;
ALTER TABLE ops_queue ADD COLUMN occurrences INTEGER NOT NULL DEFAULT 1;
ALTER TABLE ops_queue ADD COLUMN first_seen_at INTEGER NOT NULL DEFAULT 0;
ALTER TABLE ops_queue ADD COLUMN last_seen_at INTEGER NOT NULL DEFAULT 0;
ALTER TABLE ops_queue ADD COLUMN ignored_until INTEGER NOT NULL DEFAULT 0;
ALTER TABLE ops_queue ADD COLUMN reason TEXT NOT NULL DEFAULT '';
UPDATE ops_queue SET first_seen_at=created_at,last_seen_at=created_at;
CREATE UNIQUE INDEX idx_ops_dedupe ON ops_queue(dedupe_key)
 WHERE state='open' AND dedupe_key<>'';
CREATE INDEX idx_ops_priority ON ops_queue(state,priority DESC,first_seen_at);
CREATE INDEX idx_credentials_latest ON account_credentials(account_id,version DESC);
