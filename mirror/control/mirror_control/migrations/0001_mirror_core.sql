-- Fresh mirror-owned database only; not a production business DB migration.
CREATE TABLE egress (
  egress_id    TEXT PRIMARY KEY,

  url          TEXT NOT NULL DEFAULT '',
  label        TEXT NOT NULL DEFAULT '',


  max_accounts INTEGER NOT NULL DEFAULT 3,
  state        TEXT NOT NULL DEFAULT 'active'
               CHECK (state IN ('active', 'paused', 'off')),
  created_at   INTEGER NOT NULL,
  note         TEXT NOT NULL DEFAULT ''
, exit_ip TEXT NOT NULL DEFAULT '', timezone TEXT NOT NULL DEFAULT '', probed_at INTEGER NOT NULL DEFAULT 0);

CREATE TABLE accounts (


  account_id   TEXT PRIMARY KEY,
  tier         TEXT NOT NULL CHECK (tier IN ('free', 'plus', 'pro')),



  purpose      TEXT NOT NULL CHECK (purpose IN ('paid', 'free', 'off')),

  status       TEXT NOT NULL DEFAULT 'active'
               CHECK (status IN ('active', 'paused', 'off')),
  egress_id    TEXT REFERENCES egress(egress_id),

  fingerprint  TEXT NOT NULL DEFAULT '',

  exclusive_user TEXT ,
  created_at   INTEGER NOT NULL,
  note         TEXT NOT NULL DEFAULT ''
, slot_id TEXT NOT NULL DEFAULT '', slot_webchat TEXT NOT NULL DEFAULT '', slot_webchat_id TEXT NOT NULL DEFAULT '', slot_state TEXT NOT NULL DEFAULT '', codex_rt TEXT NOT NULL DEFAULT '', serving_revision INTEGER NOT NULL DEFAULT 0, client_profile TEXT NOT NULL DEFAULT '', client_profile_at INTEGER NOT NULL DEFAULT 0, client_egress_id TEXT NOT NULL DEFAULT '', binding_revision INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL DEFAULT 0, maintenance_until INTEGER NOT NULL DEFAULT 0, tags TEXT NOT NULL DEFAULT '[]', updated_at INTEGER NOT NULL DEFAULT 0, client_profile_source TEXT NOT NULL DEFAULT '', upstream_email TEXT NOT NULL DEFAULT '', upstream_plan TEXT NOT NULL DEFAULT '', upstream_expires_at INTEGER NOT NULL DEFAULT 0);

CREATE TABLE account_credentials (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id    TEXT NOT NULL REFERENCES accounts(account_id),
  version       INTEGER NOT NULL,
  session_token TEXT NOT NULL DEFAULT '',
  access_token  TEXT NOT NULL DEFAULT '',

  jar           TEXT NOT NULL DEFAULT '{}',
  user_agent    TEXT NOT NULL DEFAULT '',
  created_at    INTEGER NOT NULL, originator TEXT NOT NULL DEFAULT '', cookie_expires TEXT NOT NULL DEFAULT '{}', binding_revision INTEGER NOT NULL DEFAULT 0,
  UNIQUE (account_id, version)
);

CREATE TABLE audit_events (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  actor      TEXT NOT NULL DEFAULT '',
  action     TEXT NOT NULL,
  target     TEXT NOT NULL DEFAULT '',
  detail     TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL
);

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

CREATE TABLE heartbeat (
    name    TEXT PRIMARY KEY,
    at      INTEGER NOT NULL,
    note    TEXT NOT NULL DEFAULT ''
);

CREATE TABLE admins (
    admin_id      TEXT PRIMARY KEY,
    username      TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'active',
    created_at    INTEGER NOT NULL,
    last_login_at INTEGER NOT NULL DEFAULT 0
, role TEXT NOT NULL DEFAULT 'owner');

CREATE TABLE admin_sessions (
    sid        TEXT PRIMARY KEY,
    admin_id   TEXT NOT NULL,
    user_agent TEXT NOT NULL DEFAULT '',
    ip_digest  TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    last_seen  INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    revoked_at INTEGER NOT NULL DEFAULT 0
, absolute_expires_at INTEGER NOT NULL DEFAULT 0, csrf_secret TEXT NOT NULL DEFAULT '');

CREATE TABLE account_health (
    account_id      TEXT PRIMARY KEY,
    state           TEXT NOT NULL,
    page_status     INTEGER NOT NULL DEFAULT 0,
    api_status      INTEGER NOT NULL DEFAULT 0,
    signed_in       INTEGER NOT NULL DEFAULT 0,
    exit_ip         TEXT NOT NULL DEFAULT '',
    detail          TEXT NOT NULL DEFAULT '',


    consecutive_bad INTEGER NOT NULL DEFAULT 0,
    checked_at      INTEGER NOT NULL DEFAULT 0,
    next_due_at     INTEGER NOT NULL DEFAULT 0,
    last_ok_at      INTEGER NOT NULL DEFAULT 0
, business_state TEXT NOT NULL DEFAULT '', candy_state TEXT NOT NULL DEFAULT '', candy_answer TEXT NOT NULL DEFAULT '', candy_detail TEXT NOT NULL DEFAULT '', candy_at INTEGER NOT NULL DEFAULT 0, identity_state TEXT NOT NULL DEFAULT '', identity_detail TEXT NOT NULL DEFAULT '', tier_state TEXT NOT NULL DEFAULT '', plan_seen TEXT NOT NULL DEFAULT '', impact_seats INTEGER NOT NULL DEFAULT 0, bad_since INTEGER NOT NULL DEFAULT 0);

CREATE TABLE account_health_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id  TEXT NOT NULL,
    state       TEXT NOT NULL,
    page_status INTEGER NOT NULL DEFAULT 0,
    api_status  INTEGER NOT NULL DEFAULT 0,
    exit_ip     TEXT NOT NULL DEFAULT '',
    detail      TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL
, business_state TEXT NOT NULL DEFAULT '', candy_state TEXT NOT NULL DEFAULT '', candy_answer TEXT NOT NULL DEFAULT '', impact_seats INTEGER NOT NULL DEFAULT 0);

CREATE TABLE slot_jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id  TEXT NOT NULL,
    kind        TEXT NOT NULL,
    state       TEXT NOT NULL DEFAULT 'queued',
    detail      TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL,
    started_at  INTEGER NOT NULL DEFAULT 0,
    finished_at INTEGER NOT NULL DEFAULT 0
, binding_revision INTEGER NOT NULL DEFAULT 0, lease_until INTEGER NOT NULL DEFAULT 0, attempt INTEGER NOT NULL DEFAULT 0, worker_token TEXT NOT NULL DEFAULT '', available_at INTEGER NOT NULL DEFAULT 0, slot_id TEXT NOT NULL DEFAULT '', host_job_id TEXT NOT NULL DEFAULT '');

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

CREATE TABLE log_spans (
 id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, trace_id TEXT NOT NULL,
 seq INTEGER NOT NULL, hop TEXT NOT NULL, phase TEXT NOT NULL,
 status INTEGER NOT NULL DEFAULT 0, duration_ms INTEGER NOT NULL DEFAULT 0,
 error_class TEXT NOT NULL DEFAULT '', error_raw TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT ''
);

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

CREATE TABLE job_items (
 job_id TEXT NOT NULL REFERENCES jobs(job_id), idx INTEGER NOT NULL, ref TEXT NOT NULL DEFAULT '',
 state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
 detail TEXT NOT NULL DEFAULT '', updated_at INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(job_id, idx)
);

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
, observation_generation INTEGER NOT NULL DEFAULT 0);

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

CREATE TABLE slot_observation_sequence (id INTEGER PRIMARY KEY CHECK(id=1), generation INTEGER NOT NULL);

CREATE TABLE slot_mapping_batches (
 id TEXT PRIMARY KEY, actor TEXT NOT NULL, created_at INTEGER NOT NULL
);

CREATE TABLE slot_mapping_rows (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 batch_id TEXT NOT NULL REFERENCES slot_mapping_batches(id),
 account_id TEXT NOT NULL, prefix TEXT NOT NULL,
 old_json TEXT NOT NULL DEFAULT '{}', new_json TEXT NOT NULL DEFAULT '{}',
 state TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
 applied_revision INTEGER NOT NULL DEFAULT -1,
 credential_version INTEGER NOT NULL DEFAULT 0,
 probe_job_id TEXT NOT NULL DEFAULT '', undone_at INTEGER NOT NULL DEFAULT 0,
 UNIQUE(batch_id,prefix)
);

CREATE TABLE pb_visitors (visitor_hash TEXT PRIMARY KEY, created_at INTEGER NOT NULL);

CREATE TABLE pb_owners (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 visitor_hash TEXT NOT NULL REFERENCES pb_visitors(visitor_hash),
 account_id TEXT NOT NULL REFERENCES accounts(account_id),
 UNIQUE(visitor_hash, account_id)
);

CREATE TABLE pb_tasks (
 task_id TEXT PRIMARY KEY,
 lease_id TEXT NOT NULL REFERENCES pb_leases(lease_id),
 kind TEXT NOT NULL CHECK(kind IN ('chat','upload','research')),
 state TEXT NOT NULL CHECK(state IN ('running','completed','failed','cancelled')),
 started_at INTEGER NOT NULL, finished_at INTEGER
, conversation_id TEXT NOT NULL DEFAULT '', tool_id TEXT NOT NULL DEFAULT '', message_id TEXT NOT NULL DEFAULT '');

CREATE TABLE pb_tickets (
 ticket_hash TEXT PRIMARY KEY,
 lease_id TEXT NOT NULL REFERENCES pb_leases(lease_id),
 expires_at INTEGER NOT NULL, used_at INTEGER
);

CREATE TABLE pb_content (
 account_id TEXT NOT NULL REFERENCES accounts(account_id),
 content_id TEXT NOT NULL,
 owner_id INTEGER NOT NULL REFERENCES pb_owners(id),
 created_at INTEGER NOT NULL,
 PRIMARY KEY(account_id,content_id)
);

CREATE TABLE pb_task_files (
 task_id TEXT NOT NULL REFERENCES pb_tasks(task_id),
 file_id TEXT NOT NULL,
 PRIMARY KEY(task_id, file_id)
);

CREATE TABLE public_chrome_profiles (
 slot_id TEXT NOT NULL, profile_id TEXT NOT NULL, created_at INTEGER NOT NULL,
 PRIMARY KEY(slot_id,profile_id)
);

CREATE TABLE public_st_requests (
 admin_id TEXT NOT NULL, request_key TEXT NOT NULL, import_id TEXT NOT NULL REFERENCES chrome_imports(id),
 PRIMARY KEY(admin_id,request_key)
);

CREATE TABLE public_slots (
 slot_id TEXT PRIMARY KEY, name TEXT NOT NULL, tiers TEXT NOT NULL,
 exclusive INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT 'managed',
 state TEXT NOT NULL DEFAULT 'provisioning', revision INTEGER NOT NULL DEFAULT 1,
 proxy_url TEXT NOT NULL DEFAULT '', proxy_trusted INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
 created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
);

CREATE TABLE public_slot_operations (
 id TEXT PRIMARY KEY, slot_id TEXT NOT NULL REFERENCES public_slots(slot_id),
 actor TEXT NOT NULL, request_key TEXT NOT NULL, action TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'queued', payload TEXT NOT NULL DEFAULT '{}',
 error TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL, finished_at INTEGER NOT NULL DEFAULT 0,
 UNIQUE(actor,request_key)
);

CREATE TABLE public_slot_paused_accounts (
 slot_id TEXT NOT NULL, account_id TEXT NOT NULL, prior_status TEXT NOT NULL,
 PRIMARY KEY(slot_id,account_id)
);

CREATE TABLE "pb_leases" (
 lease_id TEXT PRIMARY KEY,
 owner_id INTEGER NOT NULL REFERENCES pb_owners(id),
 visitor_hash TEXT NOT NULL REFERENCES pb_visitors(visitor_hash),
 account_id TEXT NOT NULL REFERENCES accounts(account_id),
 tier TEXT NOT NULL CHECK(tier IN ('free','plus','pro')),
 created_at INTEGER NOT NULL, activity_at INTEGER NOT NULL,
 released_at INTEGER, release_reason TEXT NOT NULL DEFAULT ''
, expires_at INTEGER NOT NULL DEFAULT 0);

CREATE TABLE pb_recovery_observer (
 id INTEGER PRIMARY KEY CHECK(id=1),
 boot_at INTEGER NOT NULL,
 seen_at INTEGER NOT NULL
);

CREATE TABLE pb_task_recovery (
 task_id TEXT PRIMARY KEY REFERENCES pb_tasks(task_id),
 lost_at INTEGER NOT NULL,
 deadline_at INTEGER NOT NULL,
 last_checked_at INTEGER NOT NULL,
 reason TEXT NOT NULL DEFAULT 'unobserved',
 progress_key TEXT NOT NULL DEFAULT '',
 attempts_404 INTEGER NOT NULL DEFAULT 0,
 first_404_at INTEGER NOT NULL DEFAULT 0,
 read_paused INTEGER NOT NULL DEFAULT 0,
 outcome TEXT NOT NULL DEFAULT 'checking',
 released_at INTEGER,
 late_terminal TEXT NOT NULL DEFAULT ''
);

CREATE TABLE pb_execution_observer (
 id INTEGER PRIMARY KEY CHECK(id=1),
 boot_at INTEGER NOT NULL,
 seen_at INTEGER NOT NULL
);

CREATE INDEX idx_accounts_pickup
  ON accounts(tier, purpose, status);

CREATE INDEX idx_audit_at ON audit_events(created_at DESC);

CREATE INDEX idx_audit_target ON audit_events(target, created_at DESC);

CREATE INDEX idx_reqlog_at ON request_log(at DESC);

CREATE INDEX idx_reqlog_rid ON request_log(request_id);

CREATE INDEX idx_reqlog_bad ON request_log(ok, at DESC);

CREATE INDEX idx_admin_sessions_admin
    ON admin_sessions(admin_id, expires_at);

CREATE INDEX idx_health_due ON account_health(next_due_at);

CREATE INDEX idx_health_events
    ON account_health_events(account_id, created_at DESC);

CREATE INDEX idx_slot_jobs_state ON slot_jobs(state, id);

CREATE INDEX idx_slot_jobs_account ON slot_jobs(account_id, id DESC);

CREATE INDEX idx_log_at ON log_events(at DESC, id DESC);

CREATE INDEX idx_log_trace ON log_events(trace_id, id);

CREATE INDEX idx_log_request ON log_events(request_id);

CREATE INDEX idx_log_bad ON log_events(ok, at DESC);

CREATE INDEX idx_log_class ON log_events(error_class, at DESC);

CREATE INDEX idx_log_account ON log_events(account_id, at DESC);

CREATE INDEX idx_log_email ON log_events(email, at DESC);

CREATE INDEX idx_log_category ON log_events(category, at DESC);

CREATE INDEX idx_log_slow ON log_events(duration_ms DESC, at DESC);

CREATE INDEX idx_span_trace ON log_spans(trace_id, seq);

CREATE INDEX idx_jobs_state ON jobs(state, created_at);

CREATE INDEX idx_credentials_latest ON account_credentials(account_id,version DESC);

CREATE INDEX idx_accounts_slot ON accounts(slot_id) WHERE slot_id <> '';

CREATE UNIQUE INDEX idx_accounts_chrome_profile ON accounts(slot_id, slot_webchat_id)
    WHERE slot_webchat_id <> '';

CREATE UNIQUE INDEX idx_chrome_profile_lock ON chrome_imports(slot_id, profile_id)
 WHERE state NOT IN ('committed','cancelled','expired');

CREATE INDEX idx_chrome_expiry ON chrome_imports(expires_at);

CREATE UNIQUE INDEX idx_slot_host_job ON slot_jobs(host_job_id) WHERE host_job_id<>'';

CREATE INDEX idx_mapping_batch ON slot_mapping_rows(batch_id,id);

CREATE INDEX pb_running ON pb_tasks(lease_id) WHERE state='running';

CREATE UNIQUE INDEX public_slot_one_operation ON public_slot_operations(slot_id) WHERE state IN ('queued','running');

CREATE UNIQUE INDEX pb_one_tier ON pb_leases(visitor_hash,tier) WHERE released_at IS NULL;

CREATE INDEX pb_capacity ON pb_leases(account_id) WHERE released_at IS NULL;

CREATE TABLE access_grants (
 grant_id TEXT PRIMARY KEY REFERENCES pb_leases(lease_id), client_id TEXT NOT NULL,
 subject_ref TEXT NOT NULL, request_key TEXT NOT NULL, request_body TEXT NOT NULL,
 UNIQUE(client_id,request_key)
);
