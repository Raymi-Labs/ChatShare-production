# Authorization unavailable incident follow-up

Scope: mirror authorization diagnostics, based on 299e0416. Production observations
were read-only against mirror v3.3.2 (started 2026-10-20 10:02:12 UTC).

The public 503 can arise from initial ownership hydration, per-request grant
validation, or unavailable account credentials/identity profile. It is not an
upstream ChatGPT login result. Do not bypass validation or infer credential expiry
from this error alone.

The inspected current-container logs contained no status=503 or structured
status 503. This does not prove the user's earlier report resolved. The validate
and hydrate paths previously omitted the status/exception that caused their
fail-closed response, preventing precise attribution. They now log only a fixed
stage, fixed endpoint, HTTP status or exception class; no URL, grant, account ID,
headers, body or exception message. An ordinary denied grant (403) remains a
normal refusal. Malformed JSON/shapes consistently fail closed rather than
escaping as an unrelated 500.

A separate process inside the production mirror exercised 12 invalid-grant
validations against the actual internal authority: all refused correctly, with
5.12–11.62 ms latency. This tests connectivity/key handling and refusal, not the
live mirror event loop, an active visitor, or upstream identity.

Evidence in this branch's ignored work/auth-incident directory: red.txt (6 failed,
1 passed), green.txt (49 passed, including ledger/binding/checkpoint regression),
production-invalid-grant-probe.json. No production change or upstream request was
made. Main-agent public entry verification is still required after integration.

## Recovery trigger follow-up

Read-only check after 18:53 Beijing time: the originally failed Pro and Plus
completed the normal full capture/identity/plan/conversations/egress validation
and returned to ready. Their old account_health remained session_dead. Public
admission uses serviceability, not account_health, so this does not block entry.
However public_web runs its lease sweeper without the commercial health probe
loop; slots.recover_on was repeatedly consuming the unchanged old observation.

Recovery now suppresses this old observation only when the latest export is done,
its completion is consistent, and it was created strictly after health.checked_at.
The health row is not changed. Same-second, during-export and newer failures still
trigger recovery after the existing 30-minute backoff. A later failed export is
not hidden by an earlier successful export. No production writes were performed.
Regression evidence: recovery-stale-red.txt (1 failed, 16 passed),
recovery-stale-green.txt (70 passed).

## Follow-up on v3.4.1, 2026-10-20 11:24 UTC

Read-only production inspection confirmed mirror revision
`aac5dae931c32ea198b58a35bcfc91737c0a89cb`, started at
11:02:21 UTC. At 11:24:35 UTC, 81,018 telemetry events since that start
contained no HTTP 503. The container's 89,715 log lines contained no
`authorization stage=` diagnostics or literal `authorization_unavailable`.
This is a bounded observation, not proof that the reported error cannot recur.

Historical telemetry does contain 503s. The ten most recent root-page failures
were before 09:18 UTC; joining their trace IDs found only an ingress response
with `error_class=unknown`, so those records cannot identify the failing
authorization stage. The earlier acceptance incident caused by SQLite logging
blocking the event loop was already fixed in v3.3.1 and is included in v3.4.1;
it must not automatically be assigned as the cause of a later user report.

Fresh background headful public-browser validation on v3.4.1: a new anonymous
Plus visitor reached the editor, three reloads and two simultaneous additional
tabs each returned HTTP 200 and reached the editor; no observed response was
503. The test lease was released and the task browser closed. Pro was full,
so this run provides no Pro entry evidence. Sanitized local evidence:
`work/public-benefit/auth-entry-followup.json` and its `.cjs` harness.

Focused regression command (from mirror-mvp):
`PYTHONPATH=. /Users/Zhuanz/chat-mirror/carpool/.venv/bin/python -m pytest -q tests/test_authorization_diagnostics.py tests/test_ledger_sync.py tests/test_logbuffer_cost.py`
Result: 30 passed in 3.06 seconds. No application patch or new deployment was
made in this follow-up: the later report remains unlocalized. Current stage
diagnostics cover LedgerSync validate/hydrate but not every global
AccountSourceUnavailable path; absence of these messages alone is insufficient
to rule out all authorization failures.
