CREATE TABLE request_log (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  at         INTEGER NOT NULL,

  source     TEXT NOT NULL,

  request_id TEXT NOT NULL DEFAULT '',
  actor      TEXT NOT NULL DEFAULT '',
  action     TEXT NOT NULL,
  ok         INTEGER NOT NULL,
  ms         INTEGER NOT NULL DEFAULT 0,
  detail     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX idx_reqlog_at ON request_log(at DESC);
CREATE INDEX idx_reqlog_rid ON request_log(request_id);
CREATE INDEX idx_reqlog_bad ON request_log(ok, at DESC);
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
