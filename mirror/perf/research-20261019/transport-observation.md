# HTML transport timing (observation only)

## Production follow-up

beta.7 real Chrome navigation: acquire 20902.071ms of return 21254.141ms;
curl snapshot349.108ms. This confirms core handle contention for that request,
not upstream TTFB. Added fixed-vocabulary holder group/count/oldest-age snapshots
at navigation queue entry, emitted separately under the existing300char limit.
No URLs, IDs, queries or credentials enter the holder snapshot. Push releases
tracking entries; normal request ContextVar metadata is reset even on error.
Focused RED2failed3passed then GREEN11passed. No concurrency/retry change yet.

## Verified curl_cffi 0.16.3 semantics

Installed `requests/session.py`: `_request_once` awaits `pop_curl()` BEFORE
configuring/adding the easy handle. `pop_curl()` awaits Python LifoQueue.get and
constructs a Curl when the slot contains None. `_parse_response` snapshots
TOTAL_TIME into response.elapsed (timedelta), and configured curl_infos into
response.infos. Neither automatically updates as a streaming body is consumed.

Streaming request waits on `header_recved`, but `requests/utils.py` sets that
event in WRITEFUNCTION/qput on the FIRST BODY CHUNK, or perform's finalizer.
Therefore Gate.open duration is NOT strictly time-to-headers. Headers can be
received while request() remains blocked awaiting the first body chunk.

TOTAL_TIME excludes Python pool acquisition; wall-elapsed is NOT an exact pool
wait estimate: setup, Python scheduling and return parsing also contribute.
Direct pop_curl timing is handle acquisition including optional handle creation,
not pure network connect or an exact Queue.get-only span.

## Minimal implementation

TimedAsyncSession overrides pop_curl only to time its unchanged super call.
ContextVar binds timing to a single GET navigation `/` or `/c/{id}`. Other
requests have no timing row. Gate session options include only numeric curl_infos:
NAMELOOKUP_TIME, CONNECT_TIME, APPCONNECT_TIME, PRETRANSFER_TIME,
STARTTRANSFER_TIME, TOTAL_TIME, NUM_CONNECTS, HTTP_VERSION.
No debug/verbose callback, peer address, effective URL, headers or body logging.

One existing-observability event `transport.open_timing` is emitted on successful
request return, correlated with upstream.response using the existing trace.
Its detail is compact numeric/boolean JSON (no query), with these fields:

| Field | Meaning |
|---|---|
| pool_empty | Python pool was empty immediately before acquiring handle |
| acquire_ms | pop_curl wall time, includes queue + optional handle construction |
| return_ms | session.request wall time, includes acquire and first-body wait |
| elapsed_ms / curl_ms | elapsed/TOTAL_TIME snapshots at request return |
| dns_ms / connect_ms / tls_ms / pretransfer_ms / starttransfer_ms | cumulative curl timing snapshots, NOT independent durations |
| new_connections / http_version | NUM_CONNECTS and numeric curl HTTP version |

Missing info is omitted, not fabricated as zero. Zero in existing info is retained
(e.g. reused connection TLS phase). NUM_CONNECTS0 alone does not prove a healthy
reuse; proxy/multiplexing and timing phases still need interpretation. Snapshot
TOTAL_TIME vs STARTTRANSFER_TIME can narrow a body gap, not separate all server,
proxy, libcurl-internal queue and event-loop waiting.

Interpretation: acquire accounts for40s -> handle contention hypothesis supported;
acquire tiny + connect/TLS cumulative high -> setup/transport; setup tiny + high
starttransfer -> upstream/proxy/libcurl scheduling; early starttransfer but large
return/elapsed -> first-body gap or event-loop delivery. Wall-minus-snapshot is
never renamed pool_wait. No cache/retry/concurrency/session partition change.

## Verification and scope

Behavioral RED (passthrough scaffold, not missing-module import):1failed2passed
0.07s; timing event absent. Initial missing-module collection error excluded.
GREEN focused transport/cookie-checkpoint/upstream tests:32passed3.15s.
Real TCP test occupies the sole handle slot, delays body after writing headers,
then delays tail: verifies measured acquisition, no headers-only return, frozen
elapsed snapshot after full body, numeric metadata/no query leak, existing300char
detail limit. Cancellation propagates and ContextVar resets; no false success row.

First full regression found a response test double without elapsed/infos; fixed by
omitting absent metrics, without changing test assertions. That failed run hung in
teardown and was stopped; clean full rerun is the acceptance run.
No browser/SSH/production operations, no assertion of production root cause.

Clean complete mirror rerun: **1036passed70.87s** using `tests -q` plus
`--tb=short -p no:cacheprovider -o addopts= -o faulthandler_timeout=40`,
`PYTHONPATH=.` and main repo's existing `.venv/bin/python -B -m pytest`.
