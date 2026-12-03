-- Additive only: old public processes ignore this table.
-- Passive breaker: the mirror reports strong per-account signals (anonymous
-- document, repeated core 401 from several seats). A tripped account stops
-- receiving new leases until a probe or explicit confirmation clears it.
-- shadow=1 rows are observed and audited but never change admission.
CREATE TABLE pb_account_breaker (
 account_id TEXT PRIMARY KEY REFERENCES accounts(account_id),
 state TEXT NOT NULL CHECK(state IN ('suspect','dead')),
 reason TEXT NOT NULL DEFAULT '',
 shadow INTEGER NOT NULL DEFAULT 0 CHECK(shadow IN (0,1)),
 tripped_at INTEGER NOT NULL,
 updated_at INTEGER NOT NULL,
 ok_probes INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE pb_breaker_signals (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 account_id TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('anonymous_document','core_401')),
 seat TEXT NOT NULL DEFAULT '',
 at INTEGER NOT NULL
);
CREATE INDEX pb_breaker_signals_window ON pb_breaker_signals(account_id,kind,at);
-- Why a returning visitor was not placed on a familiar account (T2 reason code).
CREATE TABLE pb_affinity_misses (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 visitor_hash TEXT NOT NULL,
 tier TEXT NOT NULL,
 chosen_account TEXT NOT NULL,
 home_account TEXT NOT NULL,
 reason TEXT NOT NULL CHECK(reason IN ('full','ineligible','busy','queue','breaker','no_history')),
 at INTEGER NOT NULL
);
CREATE INDEX pb_affinity_misses_at ON pb_affinity_misses(at);
