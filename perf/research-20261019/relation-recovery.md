# Research creation provenance and recovery

## Production finding supplied by main

After beta.5/b766c137, all14 state JSON ledgers have zero research relations;
the target old research parent is owned but has no relation. Worker did not
access production. Therefore launcher adaptation alone cannot authorize its poll.

## Confirmed parser gap

CreationScanner inspected only root `message` and `conversation_id`.
Repository observed fixtures `tests/fixtures/deep_research_plus_shapes.json`
and `search_delta_completion.json` record full message envelopes under `v`
with cursor `c`, including root-add framing. A synthetic trusted invocation
inside this observed envelope is silently missed, even when fully owned.

Fix: unwrap one `v` dictionary only for root path empty and operation absent/add.
Retain full invocation validation (tool role, finished status, research resource,
matching metadata/content session IDs) and current bound ownership. Do not recurse
into arbitrary nested values or interpret partial patch payloads as invocations.
No JSON-lines or general patch folding added without captured wire evidence.

## Local verification

Commands run from worktree `mirror-mvp`, main repo `.venv/bin/python`,
`PYTHONPATH=.`, flags `-B -m pytest -q --tb=short -p no:cacheprovider -o addopts=`.

- RED `tests/test_research_recovery_contract.py`:2failed11passed0.56s.
  Both root-v and explicit root-add full invocation failed to record relation.
- GREEN that file + `test_final_research.py` + `test_research_launcher_schema.py`:
  58passed0.20s. ASGI route proves send -> owned parent -> relation -> poll200,
  foreign seat403. Split CRLF SSE chunks, foreign parent/binding, conflicting
  session metadata, partial patches, nested envelopes remain covered.
- Recovery characterization: relation persists before report arrival; restart
  and same-binding ownership hydrate preserve it; rebinding does not inherit it.
  Completed owned history200 without a prior relation reproduces local poll403
  before Gate access. These are expected fail-closed results, not failed tests.
- Complete mirror `tests` with `-o faulthandler_timeout=40`:
  **1032passed69.66s**. No browser/production validation performed by worker.

## Recovery without laundering history into authority

The business snapshot restores ownership/bindings but has no creation relation.
The history observer only extends a trusted existing invocation with a report;
it intentionally cannot create one. Ordinary restart of the same intact state
file is not proven to lose relations. Missing state and never-recorded creation
cannot be distinguished using a current empty relation list alone.

Do not blindly seed from browser poll IDs or claim creation from any readable
history. Upstream-authenticated transport proves where the response came from,
not that its tool-role metadata/session IDs could never originate in an imported
conversation or client-crafted message. Before automatic history recovery, prove
the upstream constrains those provenance fields. This has not been established.

Safe evidence-backed path: use an authenticated original creation attestation or
trusted ledger backup for the exact account/scope/conversation/tool/session;
revalidate current binding, ownership, identifier/schema, and existing relation
conflicts. An old snapshot must not overwrite current owned/binding/revocation
state. A scope change must not be silently mapped to the successor binding.
Report linkage requires its own validated completed-report fields.

If upstream can provide a server-only immutable invocation attestation, a distinct
trusted-history recovery boundary could validate exact requested parent, active
binding before and after fetch, selected graph branch, unique tool ID, exact
research resource, finished tool state, two matching session references and no
conflict with any existing relation. Merely checking these structural fields on
unattested history is insufficient. No such recovery path is added here.

## Remaining evidence needed

For already-captured actual send streams: only counts/types and validator failure
enum (role/status/resource/session metadata/content equality/identifier shape),
whether frames are full-v, root-message or partial patch. Do not return content,
session IDs, account IDs, cookies or credentials. Current production full-finished
invocation shape is NOT_VERIFIED; full-v support alone cannot prove every new
research creation now records a relation. User's original screenshot conversation
and post-fix visible functional acceptance remain main-agent browser work.
