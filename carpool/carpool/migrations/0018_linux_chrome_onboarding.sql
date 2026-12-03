-- Shared VM, isolated browser profile. No account is rebound by migration.
DROP INDEX IF EXISTS idx_accounts_slot;
CREATE INDEX idx_accounts_slot ON accounts(slot_id) WHERE slot_id <> '';
CREATE UNIQUE INDEX idx_accounts_chrome_profile ON accounts(slot_id, slot_webchat_id)
    WHERE slot_webchat_id <> '';
ALTER TABLE accounts ADD COLUMN client_profile_source TEXT NOT NULL DEFAULT '';

CREATE TABLE slot_snapshots (
 slot_id TEXT PRIMARY KEY, vm_id TEXT NOT NULL, name TEXT NOT NULL DEFAULT '',
 status TEXT NOT NULL DEFAULT 'unknown', schedulable INTEGER NOT NULL DEFAULT 0,
 schedule_disabled_reason TEXT NOT NULL DEFAULT '', region TEXT NOT NULL DEFAULT '',
 timezone TEXT NOT NULL DEFAULT '', timezone_source TEXT NOT NULL DEFAULT '',
 locale TEXT NOT NULL DEFAULT '', platform TEXT NOT NULL DEFAULT '',
 family TEXT NOT NULL DEFAULT '', runtime_type TEXT NOT NULL DEFAULT '',
 proxy_id TEXT NOT NULL DEFAULT '', proxy_host TEXT NOT NULL DEFAULT '',
 proxy_port INTEGER NOT NULL DEFAULT 0, proxy_scheme TEXT NOT NULL DEFAULT '',
 exit_ip TEXT NOT NULL DEFAULT '', proxy_timezone TEXT NOT NULL DEFAULT '',
 pool_members TEXT NOT NULL DEFAULT '[]', mapped_accounts TEXT NOT NULL DEFAULT '[]',
 tiers TEXT NOT NULL DEFAULT '[]', max_concurrency INTEGER NOT NULL DEFAULT 0,
 weight REAL NOT NULL DEFAULT 0, inflight INTEGER NOT NULL DEFAULT 0,
 last_error TEXT NOT NULL DEFAULT '', last_synced_at INTEGER NOT NULL DEFAULT 0,
 last_attempt_at INTEGER NOT NULL DEFAULT 0, sync_interval INTEGER NOT NULL DEFAULT 60,
 egress_id TEXT NOT NULL DEFAULT '', chrome_ready INTEGER NOT NULL DEFAULT 0,
 revision INTEGER NOT NULL DEFAULT 0
);

-- Payloads are private, bounded and expired by the host worker. Never SELECT *
-- from this table for rendering, audit, jobs, exports or request logging.
CREATE TABLE chrome_imports (
 id TEXT PRIMARY KEY, admin_id TEXT NOT NULL, session_hash TEXT NOT NULL,
 account_id TEXT NOT NULL DEFAULT '', profile_id TEXT NOT NULL,
 tier TEXT NOT NULL, slot_id TEXT NOT NULL REFERENCES slot_snapshots(slot_id),
 account_revision INTEGER NOT NULL DEFAULT -1, serving_revision INTEGER NOT NULL DEFAULT -1,
 binding_revision INTEGER NOT NULL DEFAULT -1, credential_version INTEGER NOT NULL DEFAULT 0,
 slot_revision INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'selected',
 created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
 bundle_json TEXT NOT NULL DEFAULT '', verified_json TEXT NOT NULL DEFAULT '',
 summary_json TEXT NOT NULL DEFAULT '{}', error TEXT NOT NULL DEFAULT '',
 chrome_session TEXT NOT NULL DEFAULT '', vnc_token_hash TEXT NOT NULL DEFAULT '',
 vnc_token_expires INTEGER NOT NULL DEFAULT 0, vnc_used INTEGER NOT NULL DEFAULT 0,
 vnc_connected INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX idx_chrome_profile_lock ON chrome_imports(slot_id, profile_id)
 WHERE state NOT IN ('committed','cancelled','expired');
CREATE INDEX idx_chrome_expiry ON chrome_imports(expires_at);

ALTER TABLE account_credentials ADD COLUMN cookie_expires TEXT NOT NULL DEFAULT '{}';

ALTER TABLE account_credentials ADD COLUMN binding_revision INTEGER NOT NULL DEFAULT 0;
UPDATE account_credentials SET binding_revision=(SELECT binding_revision FROM accounts a
 WHERE a.account_id=account_credentials.account_id);
ALTER TABLE slot_snapshots ADD COLUMN observation_generation INTEGER NOT NULL DEFAULT 0;
CREATE TABLE slot_observation_sequence (id INTEGER PRIMARY KEY CHECK(id=1), generation INTEGER NOT NULL);
INSERT INTO slot_observation_sequence VALUES (1,0);
ALTER TABLE slot_jobs ADD COLUMN available_at INTEGER NOT NULL DEFAULT 0;

-- A shared sequence makes purchase/compensation ordering stable within a second.
CREATE TABLE entitlement_events (
 sequence INTEGER PRIMARY KEY, kind TEXT NOT NULL, ref TEXT NOT NULL,
 happened_at INTEGER NOT NULL, UNIQUE(kind,ref)
);
INSERT INTO entitlement_events(kind,ref,happened_at)
 SELECT kind,ref,happened_at FROM (
   SELECT 'order' AS kind, order_id AS ref, paid_at AS happened_at, 0 AS priority FROM orders WHERE status='paid'
   UNION ALL SELECT 'compensation',compensation_id,created_at,1 FROM compensations
 ) ORDER BY happened_at,priority,ref;
CREATE TRIGGER entitlement_order_insert AFTER INSERT ON orders WHEN NEW.status='paid' BEGIN
 INSERT OR IGNORE INTO entitlement_events(kind,ref,happened_at) VALUES ('order',NEW.order_id,NEW.paid_at);
END;
CREATE TRIGGER entitlement_order_paid AFTER UPDATE OF status ON orders WHEN NEW.status='paid' AND OLD.status<>'paid' BEGIN
 INSERT OR IGNORE INTO entitlement_events(kind,ref,happened_at) VALUES ('order',NEW.order_id,NEW.paid_at);
END;
CREATE TRIGGER entitlement_compensation AFTER INSERT ON compensations BEGIN
 INSERT INTO entitlement_events(kind,ref,happened_at) VALUES ('compensation',NEW.compensation_id,NEW.created_at);
END;
ALTER TABLE payment_settlements ADD COLUMN refunded_minor INTEGER NOT NULL DEFAULT 0;
ALTER TABLE payment_settlements ADD COLUMN completed_at INTEGER NOT NULL DEFAULT 0;
ALTER TABLE payment_settlements ADD COLUMN completed_by TEXT NOT NULL DEFAULT '';
