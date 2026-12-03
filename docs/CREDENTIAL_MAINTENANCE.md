# Automatic credential maintenance

`utils.credential_maintenance.run_due_maintenance()` maintains imported fleet credentials. Application startup installs one APScheduler interval job every 60 seconds with `max_instances=1` and `coalesce=True`, independently of the older `SCHEDULED_REFRESH` setting. The pass selects credentials approaching their actual JWT expiry, with a five-minute lead plus 0–30 seconds of stable per-account jitter. A recent cache timestamp cannot extend an expired JWT. Accounts explicitly disabled by an administrator are skipped. Each pass considers a snapshot of the pool, processes at most 10 due accounts, and starts no further account after 60 seconds of elapsed work. Each renewal HTTP request has a 15-second timeout, so an in-flight last request can extend the pass beyond that 60-second start budget. A persistent stable-account cursor wraps through candidates; repeated failures at the head do not starve later accounts. Transient waits and permanent stop states are skipped before scheduling network work. This is a small-pool scheduler, not a promise to renew thousands of simultaneously expiring accounts within five minutes.

ST is the first website renewal channel. The normal `/api/auth/session` endpoint supplies a new AT and may rotate a single or chunked NextAuth cookie. The stored bundle retains ST, AT, optional RT, ID token, OAuth client and expiry together. RT uses the imported `client_id`; a missing client is `reauth_required` without sending a request under the globally configured legacy client. An omitted RT or ID token in a successful response preserves the previous field. A trusted response containing a different previously known user/workspace is rejected. JWT expiry/identity parsing is a scheduling and consistency check, not proof of website capability.

The normal `sess2ac`, `rt2ac`, registered-account `fetch_session_access_token` / `chat_refresh`, and official SSR loading paths share an account-level SQLite lease. SSR keeps this lease across its authentication and HTML fetches. If authentication rotated the cookie and the following HTML fetch fails, the valid credential result is still saved, while no failed frontend document enters the cache. Non-pool diagnostic utility behavior remains compatible; it is not an account admission path.

A lease records the stable account ID, owner, credential version, complete inventory fingerprint, renewal-source fingerprint, submission flag and 180-second deadline. Actual credential responses increment the version once, including AT-only renewal. A token-key rotation moves live user bindings, legacy conversation references, reservation keys and account tags inside the same transaction; stable seats and their generation remain unchanged. Both the version and the complete durable credential bundle are compared before submission and commit. Existing same-key imports that only supplement another credential may retain their legacy version number, but the bundle comparison still rejects a stale response. No new AT or rotated key is published into runtime caches before its commit succeeds.

Failure state is durable in `accounts.refresh_info.maintenance`, including per-channel state, reason, timestamps, failure count and next retry time:

- `credential_ready`: this credential renewal succeeded. It does not imply healthy website Chat, Memory disabled, or sellable capacity.
- `retry_wait`: a transient network failure, challenge or rate limit. Delay progresses through 30, 120 and 600 seconds; `Retry-After` can extend it. Force-refresh callers cannot bypass the wait or lease.
- `reauth_required`: explicit invalid/revoked/reused credentials, missing OAuth provenance, or an expired AT without a renewal channel. The affected primary channel stops new allocation without moving existing users or erasing history.
- `refresh_uncertain`: an RT request was submitted and its outcome is unknown, or a submitted RT lease expired after process interruption. The same RT is not blindly replayed after a restart, timeout or unrelated supplemental import. A replacement source credential can resume maintenance.

If ST is permanently unavailable but the same account also has RT, the background pass may preserve credentials through RT. This retains the independent ST failure and does not restore website health. An unhealthy account stays unhealthy until the existing capability/Memory health workflow establishes usability. No maintenance success creates a Memory proof. Invalid credentials do not automatically replace formal users' seats.

The browser frontend cache also checks the committed credential version and full inventory fingerprint. Runtime `persist_refresh_map` cannot restore an older maintained AT or erase its failure state. Operator usage counts addressed by the current credential include events already stored under the stable account ID, without rewriting historical usage annotations.

Operator checks:

1. Confirm the `credential_maintenance` job is installed by normal application startup; no separate token-refresh script is needed.
2. Inspect the account's `maintenance` state and per-channel reason in the local fleet database or internal diagnostics. Never copy the full `refresh_info` field into public logs: it contains the credential bundle.
3. For `reauth_required` or `refresh_uncertain`, supply a valid replacement credential through the existing JSON import workflow. A different ID token alone does not make a possibly consumed RT reusable. Health/capability checks still determine whether Chat can serve traffic.

There is no transaction spanning the upstream provider and local SQLite. A crash after provider rotation but before local commit may require a replacement credential. RT-only renewal does not manufacture a website ST. These local tests establish state and transport behavior with synthetic responses, not real-provider availability or browser acceptance.

From the repository root, using its Python environment:

```sh
env PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -o addopts= -q \
  tests/acceptance/chatshare/test_tc_004_maintenance.py \
  tests/test_credential_maintenance.py tests/test_refresh_bundle_cache.py \
  tests/test_rotation_account_migration.py tests/test_frontend_sync.py \
  tests/test_refresh_token_security.py tests/test_credential_log_hardening.py \
  tests/test_credential_bundle.py \
  tests/acceptance/chatshare/test_tc_003_credentials.py \
  tests/acceptance/chatshare/test_tc_002_memory_rotation.py
```

The test suite uses isolated SQLite files and synthetic transports, including two independent subprocesses racing for one RT lease. It does not need real credentials or network access.
