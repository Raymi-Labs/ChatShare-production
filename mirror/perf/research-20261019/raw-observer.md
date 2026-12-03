# Trusted research observation before browser projection

Only a successful SSE send changes its processing order:

`upstream -> current binding guard -> claim scanner -> trusted research observer
-> mandatory browser screener -> usage/stream lifetime/outcome -> client`.

The previous chain screened before claim and research. A valid invocation can
become non-authorizing after lossily replacing protected values. The trusted
observer must see original server evidence, not infer it from projected history.
Other routes, upload JSON-lines, codec selection and all invocation checks remain
unchanged. No history recovery, delta reconstruction, pool or timing edits.

## Verification

New `test_research_raw_observer.py` uses real ASGI/Pool/router and real Screener,
with synthetic Gate transport. A synthetic valid research session is included
in the screener's known-secret inventory. Both top-level and v-envelope messages
are redacted for the browser; internally the unchanged strict invocation must be
recorded, then poll200 for its own seat and403 for another seat. A sessionToken
field is also screened. No mock disables boundary screening.

RED before reorder:2failed1passed0.08s (both valid sends recorded zero relations).
GREEN targeted research/raw/recovery/round2/binding suites:105passed1.59s.
Revocation before raw chunk yields no client bytes, relation or inherited claim,
and closes the source. Existing security assertions unchanged.

Scope of the proof: this reproduces known-secret projection destroying trusted
input, not the exact real payload. Current Screener does not remove research
session field names by themselves. A control test confirms normal research
invocation survives default screening. Empty browser history cannot alone prove
why raw metadata was absent. Production proof requires a fresh actual task after
deployment with trustedrelation recorded and authorized poll200; completed old
history is not imported or used to grant relation. Worker did no browser/SSH or
production operations. Main owns separate active-handle observation work.

Test runtime: main repository `mirror-mvp/.venv/bin/python`, working directory
this worktree's `mirror-mvp`, `PYTHONPATH=.`, `-B -m pytest ... -q --tb=short
-p no:cacheprovider -o addopts=`.

Complete mirror diagnostic verbose rerun:1040passed70.10s. Initial quiet run
stalled in asyncio fixture teardown at~20%; stopped exact task PID and reran
without test changes. No broad delta support or production claim added.
