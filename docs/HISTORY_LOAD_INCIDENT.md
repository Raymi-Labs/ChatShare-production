# History loading incident — 2026-10-19

## Verified causes and patch

Production evidence supplied by the integration leader: in15minutes, list GETs
returned42925times and20016times. Successful list p50 was36.495s, max228.784s.
429s clustered in bursts. Only one stale fallback was logged (47s old).
This proves upstream refusal and latency, not the upstream limiter's policy.

Real-socket regression evidence on baseline4764513a:

- Four concurrent cold GETs opened four upstream requests before any cache fill.
- Two browser bearer stand-ins produced two requests for the same authoritative account.
- A90s successful list was pruned before429 recovery; cold retries reopened upstream.
- Two seats on one account still opened two identical upstream list requests.

The patch coalesces account/query/origin/pool source fetches and retains screened,
validated source JSON in the bounded server cache. Source bytes are **never**
returned directly: every cache read calls the existing ownership filter against
the current seat/binding. Owner retains its existing account-wide contract;
passengers do not inherit that view. Offset/limit/order variants remain separate.
Claim/release invalidates source and seat lists. Authentication and binding checks
remain before cache access and are rechecked after waiting for the fetch lock.

On native429, an actual successful snapshot up to300s old can be used; otherwise
the response is an explicit429 with a safe generic error code, not a fabricated
empty200. Account cooldown honors upstream Retry-After delta-seconds/HTTP-date,
uses60s only when unavailable, and sends remaining time on repeated failures.
No automatic retry loop, upstream error-body reflection, or transport changes.

## Verification

Working directory: `/Users/Zhuanz/chat-mirror-history-fix/mirror-mvp`.
Interpreter: `/Users/Zhuanz/chat-mirror/mirror-mvp/.venv/bin/python`.

    PYTHONPATH=. /Users/Zhuanz/chat-mirror/mirror-mvp/.venv/bin/python -B -m pytest -q --tb=short -p no:cacheprovider -o addopts=

- Initial four regressions:4failed/0.86s before patch.
- Expanded targeted security/functional suites:523passed/22.79s.
- Complete mirror suite after correcting a new test's mistaken owner oracle:
  997passed/71.62s (13new regressions at collection time).
- Final targeted suite with an additional latency test:14passed/3.07s.
- Synthetic latency (300ms upstream delay): cold0.308s, warm0.001s;
  same returned rows, only one upstream request. This is **not public-site speed**.
- Tests cover concurrent requests, seat/source filtering, owner→passenger reuse,
  query isolation, revoked binding, other-account cooldown isolation, upstream
  Retry-After180s/date surviving pruning at90s, real handler cancellation and
  exception lock release, missing authenticated cache identity.

## Browser evidence and remaining acceptance

CDP9224 inventory matched the earlier task's two chat target IDs; it did **not**
prove the screenshot came from this Chrome/profile/account. A worker-created
background tab timed out before any list response. It was closed. Existing
target973E642… was subsequently observed read-only: DOM complete,9history links,
no history-error text. No reload, click, profile export, or cookie export.
Browser lane released; existing user tabs preserved.

This is an integration-ready proxy fix, **not completed user acceptance**.
Completely cold account + native first-request429 still fails explicitly; the
patch cannot manufacture unseen upstream rows. Integration leader must combine
with the independent transport queue patch and verify actual user's Chrome:
history rows render after refresh, opening a row works, pagination works,
no persistent “无法加载历史记录”, and fresh network/visible-load timings improve.
If first-request429 persists after a quiet window, obtain only controlled error
code/schema via leader diagnostics; do not log body, headers, cookies, or tokens.

No production mutation, push, or account migration performed by this worker.
Only integration leader may deploy. Rollback is reverting this isolated commit.

## Follow-up: static fixture telemetry isolation

The integration leader's pending-task watcher located a separate teardown hang
after the old `test_multi::test_a_pass_for_an_account_outside_the_pool_is_refused`:
Reporter.loop → flush → network POST to `http://carpool.invalid`, while uvicorn
lifespan waited for shutdown. The static `two` fixture disabled LedgerSync but
left the real Reporter enabled by its synthetic carpool origin/key.

The test-only correction gives `app.state.event_reporter.settings` a dataclass
copy with empty `carpool_origin`. Pool template, signing key, authorization,
Reporter implementation and Reporter-specific tests remain unchanged. This
removes accidental external networking from this static fixture; it is not a
production Reporter cancellation fix, and the previously hung run remains
recorded as hung rather than retroactively passed.

New regression first failed on the original fixture, then verified the actual
Reporter loop drains events without any `.invalid` POST attempt, while pool
origin/key and signed list access remain intact. Targeted multi/history/static
fixture/observability suites:77passed/8.85s. Integrated full-suite verification
remains the integration leader's responsibility.

The same explicit static-authority isolation was subsequently applied to
`test_ws.ws_app`, `test_ws.ws_push_app`, `test_identity.wired`, and
`test_probe.two`. Their template origins/keys remain unchanged; only each app's
Reporter settings copy disables the synthetic destination. No global mock or
local fake-carpool integration fixture was changed.

One additional proof instantiates all five affected fixtures (including the
earlier multi.two), queues a nonempty event in every Reporter, and requires all
actual background loops to drain without any `.invalid` POST attempt. This
proof failed before the four additional fixes (1failed/1.11s), then the complete
static-isolation/ws/identity/probe/observability selection passed:
80passed/9.25s. Dedicated observability tests remain unchanged. The integration
leader independently reproduced the original ws teardown hang after its seat
filtering assertion passed; this remains separate from the green rerun evidence.

## Root cause follow-up: swallowed Reporter cancellation

Later integration evidence reproduced teardown hangs even in entry tests, so
the synthetic destination was a trigger, not the complete production cause.
The leader traced curl_cffi AsyncCurl.close awaiting its timeout checker inside
`suppress(CancelledError)`. When Reporter cancellation lands during session
cleanup, the cancellation request survives on the Task but its exception may
not propagate. Reporter then returns success or resumes retry/loop, leaving
observability lifespan's `gather(task)` waiting indefinitely.

The production correction is restricted to Reporter.flush: a finally around
each session attempt checks `asyncio.current_task().cancelling()` and re-raises
CancelledError when pending, after session cleanup. It does not uncancel tasks,
change retry delays, disable telemetry, alter normal responses, or patch curl.

Deterministic fake Session.__aexit__ swallows cancellation exactly at cleanup:
four original regressions failed in0.66s (loop200/503 and wait_for200/503).
After correction, six专项 tests passed in0.68s, additionally proving real
install lifespan shutdown joins its Reporter and normal503 retry delays remain
1/5/15seconds with four attempts. Expanded cancellation/observability/static
fixture/entry/ws selection:69passed/11.72s. Integration full-suite runs that hung remain
recorded as hung; final combined suite verification belongs to the leader.

## Post-send cooldown invalidation regression

Production beta.5 evidence from the leader: list200 before image send, then
local cooldown429 immediately after successful send. Real-socket sequence
GET200→GET429 with last-good recovery→POST conversation completion→GET list
reproduced429 before the fix (1failed/0.70s). Claim invalidation removed the
successful account source but retained its cooldown.

Send invalidation now deletes the filtered seat list while marking the source
stale instead of deleting it. Outside cooldown this forces upstream revalidation;
inside cooldown, actual last-good source rows are freshly ownership-filtered.
The source timestamp is never advanced (no extension of the300s bound).
Release/revocation keeps its previous full-source purge; cooldown is not cleared
or bypassed. No synthetic rows are added. If a genuinely new conversation is
absent from the last-good snapshot, existing known rows remain available and
the new row waits for the next successful upstream refresh; this limitation is
explicit, not claimed as immediate new-row synchronization.

Regression variants exercise both source containing the newly claimed ID and
source lacking it, cross-seat filtering, timestamp preservation, full release
purge, and the existing real-send refresh/revoked-binding suites. Actual-browser
retry usability and post-send acceptance remain owned by the integration leader.

Validation: history/seats/review_binding/multi426passed/17.77s. One intermediate
new test variant initially missed429 because FakeUpstream fixed pages precede
fail_next; the harness now removes/restores that fixed page around the forced
native429. No security assertion was weakened. Original regression RED remains
the actual post-send429 observed before changing invalidation.

## Exact history error retry exemption

Leader browser evidence: persisted history-query failure remained without new
list requests; actual retry button was blocked by sidebar default-deny scope,
with the generic package tooltip. Observed structure: nav descendant div
role=status, aria-busy=false, exact history-load error text plus one
button[type=button] labelled 重试. Quiet-window recovery removed the live error,
so production click re-verification is still the leader's acceptance gate.

The guard now opens only that bounded status/button combination (also exact
English Unable to load history / Retry). No label-wide Retry whitelist was
added. Other error text, project/plugin failures, busy status, non-nav controls,
and status containing multiple controls stay closed. A reused button loses the
temporary inline exemption once it no longer matches. Only the generic scope
tooltip is removed, not arbitrary existing explanations. The click backstop
uses its existing computed-style decision and remains consistent with opening.

Local Node stand-in DOM contract tests execute the shipped applyScopes,
isHistoryRetry and capture-click handler, rather than copied implementations.
Replaying the pre-fix shipped script fails because the exact history retries
remain closed (1failed/0.08s); guard/policy/new regression74passed/1.12s after
the fix. This is not a production-browser click claim. No browser or SSH used.

## Two-source refresh budget and freshness boundary

The original measured limit is three native list requests per account per
minute, not three UI refreshes. The current UI loads both
`exclude_conversation_origin=tpp` and `conversation_origin=tpp` on each refresh.
With20s freshness, the real socket handler at0/21/42seconds made its fourth
native request at21seconds and hit429 (regression RED:1failed/0.25s).
Last-good200 masked that native refusal; it did not prevent bucket exhaustion.

Ordinary list/source freshness is now90seconds, not20. In the controlled
rolling60s model,59s TTL still produces the fourth refusal at59.1s;60s TTL
avoids it at0/60.1/120.2.90s provides window-boundary margin. The shipped
constant is exercised at0/21/42/91/112/133/182: only two native requests per
revalidation round, six total, with actual nonempty upstream rows throughout
and no native429. This is simulated cache time, not a wall-clock production
measurement. The event-loop clock is not patched.

Unchanged data can now be up to90s old on an ordinary cached load. On429,
last-good fallback is still capped at300s from its original timestamp. Send
claim still invalidates filtered snapshots and marks source stale for immediate
revalidation outside cooldown; during cooldown it preserves real last-good
rows but cannot invent the newly created row. Release/revocation still purges
source snapshots and each replay is filtered against current ownership.

No cooldown/query isolation was loosened: full queries have distinct source
snapshots and coalescing locks, but all queries share the account cooldown.
The locks serialize identical queries, not all account traffic.90s is sufficient
for the tested fixed two-source refresh pattern, NOT a universal admission
budget: extra query variants/pagination, repeated claim invalidation, cache
eviction, or other processes sharing the same upstream account may still
exceed3/min. Those would require evidence-backed account-wide admission
control; splitting origin branches into independent quota buckets is not valid.
Cold upstream429 remains an explicit failure, never a fabricated empty200.

Existing stale/revocation/send regressions age snapshots by the configured TTL
plus10s so they still force real revalidation. The Retry-After180s test keeps
its independent90s cooldown age unchanged.

Final regression replay with only TTL restored to20:1failed/2passed in0.65s,
native refusals at21s and112s. With90 restored, the budget/history/seats/
review_binding/multi command passed429tests in18.98s. Command (mirror-mvp cwd):
`PYTHONPATH=. /Users/Zhuanz/chat-mirror/mirror-mvp/.venv/bin/python -B -m pytest -q tests/test_history_refresh_budget.py tests/test_history_load_regression.py tests/test_seats.py tests/test_review_binding.py tests/test_multi.py --tb=short -p no:cacheprovider -o addopts=`.
No browser/SSH/production mutation; deployment and original Chrome acceptance
remain with the integration leader.

## Active-send budget diagnosis (not a production fix)

Additional actual-handler characterization uses a passenger seat, two origin
queries, and a shared3-call local upstream budget. A successful new send claims
its real stream ID and marks both source snapshots stale: native calls3/4 then
produce200/429 although both browser responses are last-good200. A subsequent
cold offset query returns explicit local429 without further upstream traffic.
Two initial branches plus distinct limit/offset variants likewise exhaust the
budget on call4. These tests intentionally characterize the failure; a green
diagnostic result is NOT acceptance that history is fixed. Initial owner-fixture
experiment did not trigger invalidation: owner claims are deliberately no-op;
the diagnostic now uses a passenger to reach the real incident path.

Existing metadata cannot supply an authoritative new history row. SeatBook
stores ownership, binding/release state and research relation IDs, not a recent
list with title/origin/updated/archive/star metadata. ClaimScanner observes IDs
only. Pool.push_titles sends titles learned from successful upstream lists to
the business outbox; Pool._hydrate restores owned/released/bindings/counters,
not titles or list rows. Do not synthesize a row from ownership or assign it to
the normal branch merely because Work generation is disabled elsewhere.

Protected promises: test_seats.test_a_new_conversation_does_not_hide_behind_a_cached_sidebar
requires immediate next-read visibility; test_a_new_conversation_is_claimed_by_the_seat_that_sent_it
requires the actual new ID to belong to its sender. The cooldown regression
explicitly permits absent new rows only when the real last-good source lacks
them; it is not a replacement for the ordinary-send visibility promise.

Candidate semantics pending production query/origin evidence: preserve fresh
snapshots of predicates proven unaffected by a trusted mutation origin, while
invalidating affected/unknown predicates. Never infer a Work-empty response.
This can reduce a single normal send from two revalidations to one but does not
solve arbitrary further sends or cold variants. A complete budget solution
would also require shared account admission/serialization: serve a valid
same-query actual snapshot, otherwise wait for an admitted real upstream load
rather than manufacture200. Cancellation/revocation must interrupt waiting;
Retry-After remains authoritative. No finite-latency guarantee for unlimited
cold requests is possible at3/min. Real recent-row materialization would require
additional authoritative metadata capture and query completeness rules, not
reuse of the current ownership ledger. No production behavior change yet.

## Shared account admission implementation

The later correction adds a pool-lifetime, account-keyed rolling window of
three dispatch reservations per60s. Query/seat/binding variants share it; source
cache eviction and claim invalidation do not reset it. It is checked immediately
before Gate.open. Reservations include failed/cancelled dispatch attempts
conservatively; they are not refunded when upstream delivery is uncertain.
This bounds this process's dispatch attempts, not independently arriving
upstream traffic. Pool lifetime is weakly held; account deques retain at most
three recent reservations. No per-origin quota buckets were introduced.

If the window is full, a same-query successful source no older than300s is
immediately re-filtered against current binding/ownership and returned without
upstream traffic. A filtered entry is also re-filtered if it is the only
remaining successful snapshot. Timestamps are not renewed. The ordinary90s
freshness and claim/release invalidation remain unchanged. A new claim still
appears on the immediate successful refresh when admission is available; under
saturation a last-good source lacking that ID cannot invent it. That row waits
for the next admitted successful refresh. The300s snapshot-age bound is not an
automatic background refresh or new-row visibility SLA. This is a compromise, not
a guarantee of instant new-row visibility for unlimited sends.

A truly cold/expired query waits for admission and then reads actual upstream
data. It does not receive a fabricated empty200. During waits,250ms checkpoints
check disconnect, signed pass expiry and current binding. Cancellation releases
request-owned locks without consuming a reservation. Before serving/opening
after a wait, configured business authorization is rechecked, followed by local
binding/expiry/budget checks. A Retry-After learned while waiting extends the
wait. An already-known cold upstream cooldown still follows the existing
explicit429 contract; native upstream429 is not silently retried or erased.

Performance boundary: warm last-good budget fallback has a local regression
threshold below500ms (not a WAN SLA). With no earlier cold waiter and no longer
Retry-After, one exhausted window waits at most about60s plus a250ms checkpoint
and upstream response time. There is no fixed maximum under sustained cold
contention; the scheduler does not promise FIFO. A real earlier test client's
30s timeout reproduced during such a wait. Thus cold-path perceived latency is
NOT solved, and proxy/browser timeouts need real-user validation; lengthening
them alone is not an experience improvement. Never label this change full LIVE
acceptance based on local tests.

For real-browser steady-state no-budget-overrun claims, all relevant list
traffic must go through this single live process/pool/account identity, without
counter-resetting restarts, external direct tabs, another deployment/process,
or hidden server-side document/loader list calls. Actual upstream limits must
also match the measured rolling3/min model; remote arrival jitter and unknown
quota policy remain outside a local dispatch proof. Fixed two-source90s loads
fit comfortably; sends/variants share the remaining slots and fall back/wait.
This does not prove that a third-party429 cannot still occur.

Gate.open source inspection confirms no local list token bucket: it calls
AsyncSession.request and copies response.status_code to Upstream.status; the
observer records that result. Its token lock is for authentication refresh,
not list admission. Existing `up#...429` records therefore represent a real HTTP
response from the outbound route, not a local Gate quota-generated status.
Whether the responding limiter is the origin or an intermediary cannot be
established from this code inspection alone.

Acceptance RED committed separately: fourth native dispatch occurred despite
the three-call budget (1failed/0.87s). GREEN extends it to release the test
window and require actual nonempty200, while retaining immediate c-new
visibility on the admitted third read. Further regressions cover fast
last-good re-filtering, cancellation, local revocation, remote grant revocation,
late Retry-After, expired snapshots, account and pool separation. Earlier
failure-characterization tests explicitly bypass admission only to preserve
their original diagnostic oracle. The old four-query isolation test uses a
short real window but retains all isolation and four-native-read assertions;
its original30s client timeout remains recorded as failure, not reclassified.

Final targeted command (mirror-mvp cwd):
`PYTHONPATH=. /Users/Zhuanz/chat-mirror/mirror-mvp/.venv/bin/python -B -m pytest -q tests/test_history_admission.py tests/test_history_load_regression.py tests/test_history_refresh_budget.py tests/test_history_budget_paths.py tests/test_seats.py tests/test_multi.py tests/test_review_binding.py --tb=short --show-capture=no -p no:cacheprovider -o addopts=`.
Result441passed/23.66s. The admission release test advances only app cache/
admission monotonic time by61s, not the event-loop clock, and requires the fourth
actual handler response200 with real nonempty upstream rows. Separate local
last-good latency replay measured0.0008s (1passed/0.55s overall). Full integrated
mirror suite and original Chrome/production acceptance remain leader-owned.

## Complete-source normal projection: bounded compatibility RED

Leader live evidence: identical flags with only exclude_conversation_origin=tpp
deleted yielded200/1487ms, ten visible rows with conversation_origin explicitly
null on every row. The excluded branch repeatedly returned429 while tpp returned
a real empty200. This supports a request-shape compatibility investigation, not
equivalence of no-origin and normal queries. Browser items10/total11 is not raw
source completeness evidence; ownership filtering may have already removed rows.

Authorized minimal contract: use the existing screened server-only list-source
snapshot before seat filtering, scoped to the same Pool/account/host and exact
non-pagination flags/order. Require raw offset0, total exactly equal to raw item
count, unique valid IDs, no missing-conversations signal, and every row carrying
conversation_origin with a value in null/chat/tpp. Missing/unknown/invalid origin,
duplicate IDs, partial pages or different flags never qualify. A complete source
can supply normal by origin exclusion first, current binding ownership filtering
second, requested pagination last; total is the full seat-owned normal count.
Never merely slice a mixed page or use the client's filtered total as proof.

The bounded fast path can reuse the existing source cache and admission/cooldown;
it needs no new large collection store. Native Work requests remain untouched.
If completeness cannot be proven, retain the original native normal path for
large accounts, not an empty success or an eager multi-page scan. Any later
canonical source acquisition should perform at most one no-origin read through
normal admission for a compatible cold source; it must not add both a native
normal probe and multiple fetches to every normal request. Exact cold-fetch
policy and concurrency implementation are not part of this RED-only commit.

The actual-handler RED seeds a raw mixed source (own Work, foreign normal, two
own normal rows), then makes the broken native exclude route return429. Normal
first-page, middle-page and proven-empty-tail requests must instead project the
complete source without another native request. Guard cases require unchanged
native failure when raw source is truncated, origin missing/unknown, missing
conversations flagged, raw offset nonzero, duplicate IDs or flags differ. These
guards deliberately preserve large-account fallback. No production code changed.

RED command (mirror-mvp cwd):
`PYTHONPATH=. /Users/Zhuanz/chat-mirror/mirror-mvp/.venv/bin/python -B -m pytest -q tests/test_history_normal_projection.py --tb=short --show-capture=no -p no:cacheprovider -o addopts=`.
Actual result3failed/7passed in2.79s: all three valid complete-source projections
still reach native429; seven unproven-source native fallback guards pass.

The subsequently confirmed pagination contract supersedes the earlier
seat-before-page RED: origin exclusion precedes normal pagination, and current
seat filtering remains AFTER pagination, exactly as on the native path. The
corrected actual-handler RED is5failed/7passed in2.76s. New pure helper
history_projection.py proves raw completeness and performs only origin/page
projection (no ownership or storage). Its22 unit cases passed in0.04s. The
bounded query parser recognizes only the measured all-false flags/order=updated,
unique parameters and explicit nonnegative offset/positive limit; unknown
flags/search/duplicates/Work queries retain native behavior. Raw completeness
also rejects true missing-conversations, duplicate/invalid IDs and envelope
surprises. Wiring and cold-source acquisition are not implemented in this step.

## Complete-source projection wiring and cold startup

The small compatibility path now scans only existing bounded list-source cache
entries with the identical host/Pool/account prefix and the measured query shape.
The all-false flags/order=updated must be explicitly present. A proven complete
no-origin RAW source projects normal before native pagination; _history_from_source
then applies the current request's binding/seat filtering. The projected normal
account total is passed to the EXISTING seat filter, which retains its native
current-page-hidden-row count adjustment. This intentionally does not introduce
a separate seat-based pagination/total scheme. Work requests are untouched.

Fresh sources reuse90s freshness; if account cooldown or admission is exhausted,
a proven complete same-shape source can be reused up to the existing300s age
bound without renewing its timestamp. A fresh complete source is considered
before any old unproven source can suppress probing. Nothing is inferred from
the client-visible items/total. An actual-handler guard explicitly constructs
client10/total11 from raw11items/total12 and requires native failure, not alias.

On a cold eligible normal request, the handler automatically requests one
canonical no-origin offset0 page (same requested limit and same exact flags).
It invokes the EXISTING handler with a replayable GET body, so authorization,
source-key request locking, admission/cooldown, screening and source storage all
remain the normal path. It is not a public/internal endpoint or new cache type.
Concurrent cold normal pages with equal limit share this canonical source lock:
three concurrent pages are tested to require one native no-origin request.

If the resulting raw source is complete, normal is projected with no excluded
native request. If it is incomplete/unknown, the ORIGINAL native normal request
is preserved, and a matching unproven raw source younger than300s suppresses
further source probes (including subsequent normal offsets/limits). Thus a cold
large account can pay one source+one native request initially, but repeated
normal reads do not keep double-fetching. Unknown query shapes never take this
compatibility path. If no-origin itself returns429, existing account cooldown
still applies; this does not bypass real upstream limits or invent a success.
Native source/filter snapshots may still be served by their original cache
rules. No eager source pagination, new collection store or larger budget added.

Safety/correctness checks cover mixed Work/foreign/owned ordering; normal first,
middle and genuinely empty-tail pages; raw completeness; missing/unknown origin;
different flags; duplicate IDs; nonzero source offset; concurrent cold acquisition;
native large-account success and single-probe behavior; cross-seat/account
isolation and revoked binding; and old-unproven/new-complete coexistence. The
older native-budget characterization now omits a flag (outside the measured
alias contract) without relaxing assertions. The dual-source TTL test fixture
now supplies live-observed explicit-null origins, so no-origin replaces, rather
than adds to, the normal dispatch; all original budget/count assertions remain.
An intermediate run exposed these fixture-shape differences (6failed/471passed),
not security assertion failures; they are recorded separately from final GREEN.

Process hygiene: PID29402 was checked via ps+lsof and belongs to the research
worktree, not this history worker; it was NOT terminated. Only targeted suites
were run here; main owns full integration and real Chrome acceptance.

Final targeted GREEN:482passed/29.22s using history_admission,
history_load_regression,history_refresh_budget,history_budget_paths,seats,multi,
review_binding,history_normal_projection,history_projection_helper. Focused
projection/helper replay:41passed/4.18s. Command (mirror-mvp cwd):
`PYTHONPATH=. /Users/Zhuanz/chat-mirror/mirror-mvp/.venv/bin/python -B -m pytest -q tests/test_history_admission.py tests/test_history_load_regression.py tests/test_history_refresh_budget.py tests/test_history_budget_paths.py tests/test_seats.py tests/test_multi.py tests/test_review_binding.py tests/test_history_normal_projection.py tests/test_history_projection_helper.py --tb=short --show-capture=no -p no:cacheprovider -o addopts=`.
git diff --check passed. Cold compatibility is only established when the whole
raw account collection fits the fetched page; a cold limit1 query on a larger
collection still uses native fallback, rather than silently fetching a larger
page or claiming completeness. No production/browser/SSH operations performed.
