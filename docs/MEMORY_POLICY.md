# Shared-account memory policy

Shared accounts are admitted to **new** seats only after an authenticated settings probe proves that the account's memory controls are disabled. The probe is separate from credential health: a failed or unknown memory check stops new allocation, while existing bindings remain on their account and are not migrated automatically.

The probe reads `/backend-api/settings/user` with the account workspace header and cache bypass. Legacy accounts use strict boolean `sunshine=false` and `moonshine=false`; modern accounts are identified by the unified `m3m` surface and must accept an actual `PATCH /backend-api/settings/account_user_setting?feature=m3m&value=false`, followed by a no-cache read showing `m3m=false`. A field that merely happens to be `false` is not proof. If `hive_referenced_in_internal_knowledge` is present it must also read `false`.

Each run first records `unknown`, so an older `ok` record cannot survive a failed refresh. Successful evidence is stored in `account_probe_dimensions.dimensions.memory_policy` and is valid for 30 minutes. The scheduler runs this settings-only maintenance every ten minutes for currently healthy accounts. Errors are bounded and logged by type only; no settings response or token is written to logs. If persistence fails, the current process blocks new supply until a later successful write; restart limitations are described below.

The mirror allows GET and unrelated settings through. Attempts by a mirror user to enable a managed memory feature are rejected before egress, including ambiguous duplicate query/body forms. Workspaces cannot turn memory back on through the shared upstream.

A full health scan replaces its health evidence before running memory preparation, so new allocation can be briefly unavailable during the scan. Settings-only maintenance merges its dimension without overwriting credential or service evidence. Database write failure blocks supply in the running process; after a restart, old persisted proof is still bounded by the 30-minute expiry. Existing bindings bypass this new-supply qualification. The account health count remains a credential-health metric; sellable capacity requires both health and memory qualification.

Verification: `env PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -o addopts= -q tests/acceptance/chatshare/test_tc_002_memory.py tests/acceptance/chatshare/test_tc_002_memory_rotation.py tests/test_memory_policy.py`. For operations, the existing explicit fleet health check prepares memory too; normal running processes perform the settings-only maintenance automatically. No schema or new configuration is required.

An account with no policy evidence initially cannot supply new users. The first scheduled check begins within ten minutes plus up to one minute of jitter; large fleets additionally wait for the four-worker queue. Each upstream settings request has a 15-second timeout. A manual full health check can prepare it earlier. Same-process checks are serialized by stable inventory account ID, including checks queued across an ST rotation. After credential verification the check resolves that same ID to its current token and snapshots its credential version before settings I/O. The final proof write compares the ID and version under a SQLite write transaction: a further rotation (including a return to the original token), deletion/reimport, or rejected persistence cannot be reported as successful preparation. A stale rejected write neither replaces nor blocks a newer generation’s evidence. Multiple server processes still do not share a maintenance lease; simultaneous same-version checks across processes remain a later-stage limitation, although credential-generation compare-and-swap is enforced by SQLite.


## Non-production acceptance fixtures

`scripts/acceptance_seed.py` explicitly seeds legacy-off synthetic policy evidence for the four `acc-pool-*` accounts it creates. These entries are marked `acceptance_fixture_only`: they support local capacity/UI scenarios and are **not** observations of an upstream account. Both the script and direct `seed_pool_accounts()` calls refuse production. No live credentials are read and the routing gate is not bypassed.

From the repository root, use isolated local databases (never a production database):

```sh
env PYTHON_DOTENV_DISABLED=1 APP_ENV=development \
  FLEET_DB_PATH=work/acceptance/runtime/data/chat2api.db \
  SESSION_DB_PATH=work/acceptance/runtime/data/sessions.db \
  AUDIT_DB_PATH=work/acceptance/runtime/data/audit.db \
  .venv/bin/python scripts/acceptance_seed.py
```

Configure the local acceptance server to use those same databases. Synthetic memory proof expires after 30 minutes, just like other proof; rerun the same idempotent command to refresh it. A real healthy-account maintenance check may replace synthetic evidence with unknown, because these accounts cannot authenticate upstream. Reseeding is only for isolated fixture runs, never a method to qualify real accounts.
