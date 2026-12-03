# Isolated console and metadata pipeline

`/console` is an additive preview. It is **not ready to replace `/admin`**: the real
candy spike, public entry-to-mirror trace propagation, remaining job types and
production workflow verification still need completion. LOG-01 durable collection
and storage was separately staging-accepted and deployed as `v3.0.5`; this does
not mark the entire console or tracing roadmap complete. Current identity,
browser evidence and rollback are recorded in `archive/root/RELEASE_PLAN.md`.

## 最终操作验收

2026-10-21 用户确认：严肃的最终端到端验收须在用户本机活跃的常用 Chrome 中模拟真人操作，通过才算最终通过；独立 profile 与 API 探针仅作辅助。具体步骤、原身份保护和证据要求见 [操作与验收手册](MANUAL_ACCEPTANCE.md) 首节。

## Ownership and migration

- Implementation lives in `carpool/console`, `carpool/observability`,
  `carpool/logging.py`, `templates/console`, `static/console`, and the two mirror
  modules `observability.py` and `candy.py`.
- Existing `app.py` files and mirror `upstream.py` contain only small wiring
  changes. Slot onboarding now shares the existing job, audit and cookie validation
  boundaries; see the Linux Chrome section below.
- The merged baseline contains `0016_review_quote_fencing.sql` and `0017_admin_v2.sql`.
  `0018_linux_chrome_onboarding.sql` adds sanitized slot snapshots, private expiring
  import drafts and Linux Chrome provenance. A VM may host several accounts, but
  each browser profile remains unique. Migration does not bind live accounts.
- User revocation, refund and slot configuration refuse to execute without both
  the review-fix runtime validation API and outbox schema. Slot export reuses
  `slot_jobs`; it does not implement a second binding, outbox or lease protocol.
- `accounts.revision` protects console writes only. Existing admin/worker writes
  do not yet increment it. The coordinator must cover those writers before
  calling optimistic locking complete across the merged application.

## Local verification

Run commands from the specified directory with synthetic configuration only:

```sh
# cwd: carpool/
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest tests/test_console_v2.py -q

# cwd: mirror-mvp/
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest tests/test_observability.py -q
```

The local demo seeds 400 synthetic accounts, six synthetic paying users, health
faults, a trace and operator tasks. It refuses a non-loopback origin, non-demo DB
basename or a configured internal key. Existing demo users are reused, the demo
administrator password is regenerated, and credentials are written to a private
file without terminal output.

```sh
# cwd: carpool/
CARPOOL_DB=../work/admin-v2/demo.db \
CARPOOL_ORIGIN=http://127.0.0.1:8918 CARPOOL_PORT=8918 \
CARPOOL_ENTRY_KEY='' CARPOOL_SECURE_COOKIES=0 \
CONSOLE_DEMO_LOGIN=../work/admin-v2/demo-login.json \
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m carpool.console.demo
```

Do not print or commit `demo-login.json`, database files, logs, browser profiles
or production configuration. `work/` is ignored by the repository. HTTP,
background browser and mutation scripts/evidence are in `work/admin-v2/`;
the browser runner is `/tmp/playwright-test-console.js`. The final task report
is `/tmp/codex-admin-report.md`.

## Runtime behavior

The observability lifespan starts a durable event writer, the leased console
job worker and the log scheduler. Ordinary events and the legacy request-log
projection use `<CARPOOL_DB>.telemetry`, with a separate
`<CARPOOL_DB>.telemetry.buffer` FULL-synchronous outbox. Ordinary capture never
takes the business write lock. The original request middleware still supplies
the user-facing request ID; TraceMiddleware owns capture, avoiding double writes.
Business audit/security/order writes remain in their original transaction.
Committed rows are exported with a destination-transaction cursor, without
moving/deleting legacy tables. Unified event reads, account timelines, search,
CSV and SSE use destination IDs. A rollback is never exported. Body content and
credentials are excluded.

`/internal/log` accepts at most 100 events/spans and 256 KB per authenticated
request. Old outcome fields remain supported through this same authenticated,
size-limited, redacting handler; there is no second legacy route. A response
`accepted=N` confirms a durable receiver outbox commit. Optional `event_ids`
(32 lowercase hex characters each, events first then spans) survive retries and
batch regrouping; the receiver deduplicates each ID. Legacy payloads without
IDs cannot provide exact replay deduplication. `/internal/log` is excluded from
ordinary request capture to prevent recursive amplification.

The receiver also accepts the mirror's exact `response.decode_failed` event.
This diagnostic must not reject an otherwise valid mixed batch; unknown event
names and private fields still fail the typed metadata contract.
The same exact contract includes `transport.open_timing` and
`transport.pool_holder`; a source-inventory regression guards literal mirror
emissions against receiver drift.

Configured mirrors store their outbox in `<MIRROR_STATE>/telemetry.buffer`
(`state/telemetry.buffer` when MIRROR_STATE is empty). Preserve this directory
across restarts. Only a matching `accepted` count removes a batch. An old server
that returns only `ok` leaves the batch pending: update the receiver first.
400/413 are explicit terminal rejections, counted before removing the invalid
batch; transport failures, 403 and 5xx retain the batch. Cancellation also retains
it. A disabled standalone reporter drains its diagnostic in-memory sink without
network delivery. Receipts are retained for 365 days; deduplication is guaranteed
within that retained receipt window, not for arbitrary replays years later.

Ordinary detail/spans/request projections and minute buckets retain 14 days;
hour buckets retain 90 days; auth/order/admin/security events retain 365 days.
Aggregates increment in the event insertion/deduplication transaction, so late
events do not overwrite totals after detail expiry. Log jobs maintain the
independent store; task ownership and heartbeat updates remain in the business
database. Existing business history is read-only compatibility data, not a
destructive migration. Existing business audit retention remains unchanged.

`GET /console/logs/status` requires the normal console session. It returns
backlog, failure/rejection counters, byte usage, capacity state and last reported
producer usage. Failure/rejection counters persist when the buffer device is
writable; if it is unavailable, runtime counters and `log.counter_unavailable`
remain evidence. No implementation can persist a counter on an unavailable disk.
Mirror producer IDs and usage survive restarts; stale producer reports retain
their last byte count and include `observed_at`, rather than claiming zero usage.

Capacity settings (no new dependency or secret required):

| Setting | Default | Meaning |
| --- | --- | --- |
| `LOG_BUDGET_BYTES` | 80000000000 | 80 GB accounted budget; receiver rejects new acceptance at capacity |
| `LOG_WARNING_RATIO` | 0.70 | Warning threshold |
| `LOG_CRITICAL_RATIO` | 0.85 | Critical threshold |
| `LOG_BUFFER_BYTES` | 67108864 | Pending payload ceiling per outbox; also limited to 10,000 receiver envelopes / mirror rows |
| `LOG_ACCOUNT_PATHS` | empty | OS-path-separated files/directories for rotations, copies and other local log artifacts |

Accounting includes telemetry and buffer DB/WAL/SHM, the business DB/WAL/SHM
(a conservative overcount because audits share that DB), configured extra paths,
and mirror-reported local usage. Configure rotation/copy paths on their owning
host; do not also include a mirror-reported path at the receiver or it will be
counted twice. `external_paths_configured=false` means rotation/copy inventory
has not been configured, not that those bytes are zero. Unreachable/unconfigured
hosts cannot be measured by this local process. Thresholds never shorten data
retention. Accepted backlog can temporarily take final storage above budget;
new acceptance then returns 503, preserving the sender outbox. Monitor rejection
and backlog counters. Adding capacity or restoring the device resumes delivery;
do not delete unexpired events to clear an alert.

Local synthetic verification, from the respective project directory:

```sh
# carpool
python -m pytest tests/test_log01_acceptance.py tests/test_log01_storage.py tests/test_console_v2.py -q
python tools/benchmark_log01.py --requests 300 --events 5000
# mirror-mvp
python -m pytest tests/test_log01_delivery.py tests/test_observability.py tests/test_reporter_cancellation.py tests/test_static_fixture_isolation.py -q
```

The benchmark measures ASGI requests against synthetic SQLite, 10 concurrent
requests, a 5,000-event backlog and 100-row queries. It does not establish
production capacity, network latency or browser performance. LOG-01 does not
claim LOG-02–04 correlation/UI delivery or deployment verification.

2026-10-19 local sample (`--requests 300 --events 5000`, no concurrent test run):

| Measurement | Logging off | Logging on |
| --- | --- | --- |
| Request p50 | 1.195 ms | 11.409 ms |
| Request p95 | 8.033 ms | 14.667 ms |
| Request p99 | 22.014 ms | 36.226 ms |
| Requests/s | 4013.2 | 821.9 |

Durable acceptance: 31,116 events/s; final writes: 17,673 events/s;
5,000-event backlog drained in 0.283 s; mean 100-row query: 0.515 ms;
accounted files: 6,055,848 bytes. These are one local paired sample, including
FULL-synchronous acceptance cost, not a performance pass threshold. A concurrent
test run produced 0.842 s backlog drain and 26.442 ms request p95; host load and
sample order matter. Long-duration/80-GB-scale and production measurements remain
unverified.

Final local verification on the LOG-01 implementation checkout, base
`0f5e0164615ad1861491e1f8134f024dded77dd5`:

```sh
# cwd: <log01-impl>/carpool — 994 passed, 1 existing Starlette deprecation warning, 78.61 s
PYTHONDONTWRITEBYTECODE=1 /Users/Zhuanz/chat-mirror/carpool/.venv/bin/python -m pytest --basetemp=work/log01-tests -q

# cwd: <log01-impl>/mirror-mvp — 158 passed, 22.86 s
PYTHONDONTWRITEBYTECODE=1 /Users/Zhuanz/chat-mirror/mirror-mvp/.venv/bin/python -m pytest --basetemp=work/log01-tests \
  tests/test_log01_delivery.py tests/test_observability.py tests/test_reporter_cancellation.py \
  tests/test_static_fixture_isolation.py tests/test_multi.py tests/test_proxy.py tests/test_ws.py \
  tests/test_identity.py tests/test_identity_runtime.py tests/test_probe.py -q
```

Both package imports were checked to resolve inside this worktree. The protected
`tests/test_log01_acceptance.py` initially failed with count 0 instead of 1 and
now passes unchanged. The protected test contract is unchanged. Additional
evidence covers an `os._exit(0)` process crash, mid-transaction failure, lost
acknowledgements, sender restart, deduplication, retention boundaries, business
write-lock isolation, full-app legacy ingestion, redaction, pagination and tail
cursors. Focused `ruff check --select F,E9` and `git diff --check` passed.

Console job execution: `fleet.batch`, `log.rollup`, `log.purge`. The host worker
also executes `slot.sync`, `slot.probe` and `chrome.open/capture/validate/close`. Supported
batch actions: pause/enable, probe, export, egress, tier, purpose, maintenance,
add/remove tag. Export completion currently means the existing slot queue
accepted the request; consult the separate slot job for its actual export result.
Do not interpret it as a completed credential export.

The five heartbeat names are always displayed. Missing health/candy heartbeats
remain visibly missing. Health v2 is used by console probes; the old automatic
scheduler is not switched in this branch. No real candy scheduler is enabled.

Candy's fixed prompt, verdict rules, retry limit and Gate-only protocol are
implemented and tested against a fake upstream. `/internal/candy` returns
`spike_not_verified` until an explicitly verified `Protocol` is installed for
each plan. There is intentionally no guessed production model or Sentinel
request schema. The real Plus spike must return 21 before enabling scheduling;
then verify Plus and Pro separately. The coordinator must first confirm quota
consumption with the user. Reply bodies never leave the transient parser.

## Coordinator switch

`CONSOLE-SWITCH.patch` is a concrete **deferred** patch. It passes `git apply
--check` and a scratch-copy HTTP replay of the seven redirects and policy wiring,
but must be checked again after review-fix is merged.
It changes the prefix to `/admin`, makes `routes_admin.ADMIN_PAGES` the sole
seven-page navigation source, stops mounting the old router, and selects the
health-v2 policy for the existing health timer. Alias routes inside console then
provide the specified 303 redirects, including `pool?acc=`.

**Do not apply the switch until the report's missing work is resolved.** In
particular, removing the old router would currently remove the old offer,
announcement, manual-order and account-move workflows; they have not all been
ported into the new console. The patch is wiring, not a claim of release readiness.
The existing health timer would still need job-center integration after its
policy import is switched.

Review-fix's binding protocol requires a coordinated site/mirror/worker change
and stopping the old worker. Although migration 0016 itself is additive, that
does **not** prove mixed-version rolling release or rollback of one service is
safe. Follow `REVIEW_FIXES.md`, back up the database, validate binding isolation
and outbox delivery, and use a matched site/mirror/worker rollback set. This
branch contains no deployment or production mutation commands.

## Slot observability and unified import

`/console/slots` is a first-level page. Fleet rows, account detail and the wizard
share sanitized VM/proxy/pool/capacity/scheduling/error metadata. Snapshots older
than three 60-second cycles are stale; failures preserve the last success time.
Refresh and probe queue jobs; there are no VM lifecycle controls.

`/console/imports` is the shared new/existing/manual/batch entrypoint. Existing
detail links preselect the account; unbound accounts require the fixed Codex
mapping and explicit confirmation. New identity is detected during validation.
An import remains a preview until its final confirmation. Missing slot metadata,
unsupported Chrome versions, wrong identity/tier/device/timezone/exit, guest or
Free all fail closed. Direct accounts are no longer eligible to serve or sell.

The former advanced-config credential and egress fields now direct operators to
the wizard. Server-side legacy replacement submissions are also refused. Import
commit checks account, serving, binding, credential and operational slot versions
in the same transaction as credentials, the captured profile, binding and audit.

noVNC assets and WebSocket are proxied by the authenticated console. Tokens never
appear in URLs; a token is single-use, expires in 60 seconds and binds the admin
login session to a 15-minute account draft. Capture revokes live interaction.
Private payloads are never rendered or logged and are cleared on completion,
cancellation or expiry. Audit contains only target, actor, state and version.
The host worker finalizes cancelled and exhausted jobs together with their draft:
private payloads are cleared, cancelled profile locks are released, and exhausted
previews can be retried from the wizard. The console worker recovers only its own
job kinds. Batch preview shows target/tier/slot/exit/timezone, ST presence and the
initial validation status; each item links to its current result and confirmation.

Configuration, the read-only panel-probe deviation, Linux runtime installation,
Free-policy conflict and coordinated acceptance steps are documented in
[`deploy/linux-chrome/README.md`](../deploy/linux-chrome/README.md).
Desktop/mobile screenshot acceptance and real Linux/upstream acceptance must be
reported separately from synthetic HTTP/WebSocket and pytest results.
