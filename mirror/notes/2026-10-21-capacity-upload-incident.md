# Busy entry, multifile upload and history-read incident

User screenshots: first greeting receives the site's account-busy text; multiple
attachments show failed upload with the same busy toast; another view says the
conversation cannot load. These do not establish cross-visitor content leakage.

Main-agent reproductions before patch:
- Local real SQLite admission: account A has one visitor/four running tasks,
  account B two visitors/no running task. New visitor is assigned A, then its
  first task gets SoldOut with the exact screenshot message. Production also
  had two Plus accounts at four tasks while nine others had no running work.
- Real production background headful browser selected six small PNGs at once.
  File creation returned one429, blob PUT returned two429; other transfers201
  and processing200. The UI showed failed uploads. Requests were rejected by
  our local shared task-capacity gate, not an upstream quota response.
- Single small image recognition and PDF reading passed. PDF owner metadata,
  simple/download and signed download200; other visitor403. Original Word
  test reached expected document text then failed a stale screenshot selector;
  it is a harness failure, not an upload failure. A noise-image test used the
  wrong color oracle and timed out; retain it, do not infer upload failure.
- Recovery repeatedly reads every task every30s. Production captured137 generic
  RuntimeErrors. Three independent account history reads returned200, subsequent
  reads429. One captured assistant node was finished_successfully/end_turnfalse,
  without children: this is NOT proof of completed conversation work. No unknown
  task has been released. User's history-error screenshot is not yet causally
  reproduced; reduced recovery pressure does not prove every429 fixed.

Fix scope:
- New visitor allocation prefers accounts below the existing processing limit.
  Existing lease/history/email bindings stay fixed; seats are not task permits.
- Upload-only admission waits up to10s in250ms steps using one idempotent task ID.
  No upstream replay or capacity increase; cancellation before dispatch releases
  proven admission. Long saturation still reports429 rather than promise success.
- Recovery groups same-resource reads and budgets one resource/account/90s,
  rotates pending resources and respects bounded429 backoff. Existing strict
  ownership and terminal oracles remain. Frontend has its own upstream budget;
  recovery throttling cannot guarantee absence of all429.
- Diagnostics preserve fixed upload stage names but redact IDs, filenames, query
  and signed paths. Busy decisions now distinguish task busy/upload wait timeout.

Verification index (ignored local work/incident-20261021-capacity-upload):
`multi-upload.log` original RED, `candidate-multi.log` public candidate,
`mirror-full.log`, `carpool-full.log` (one clock-fixture failure),
`carpool-full-final.log` corrected independent monotonic clock proof. No tests
removed or weakened: recovery integration now checks no second read at89s,
read at90s, unchanged terminal and899/900/901s lease semantics.

Runtime source candidate c36fac9de5e2fe27540898f5eae4bec2e3615239; subsequent
8c971859 only adjusts cross-module test clock. Candidate real multifile+read+history acceptance passed before production promotion.

## Integrated evidence and release

Main complete mirror suite:1317 passed in84.30s. Main complete site suite:
1218 passed in104.36s, one pre-existing library deprecation warning. Candidate
real six-PNG flow: six blob201 responses, all processing200, no failed attachment
labels, model recognized blue circles/yellow rectangles. A separate candidate
PDF was read correctly; owner metadata/simple/download200, another anonymous
visitor on the sole active upstream account403, signed download owner200/other403.
Reload of the real document conversation retained expected text.

Site/mirror deployed v3.4.7 from c36fac9de5e2fe27540898f5eae4bec2e3615239.
Mirror sha256:2b9f306069b2ac1ed0e12d19cfd238852f6a36f4492ae9d3cc9899d3cd858d66;
site sha256:0165fbea92b72994eb3d10acb8d77d55607b0efe1e141f6cb1726180dc6853d3.
Worker and account runtime processes were not restarted. Both promoted services
running/restart0; DB quick_check ok/FK errors0. Borrowed Plus restored exact
binding; candidate credential removed. Rollback preview passed, points to
mirrorv3.4.6/sitev3.4.4, preserves live data.

Fresh log review still sees genuine account_task_busy and upstream recovery429;
these are not erased by a successful fresh visitor. The observed500 exception
class was ClientDisconnect (12 at sample), unchanged from prior incident.
Do not call the entire site error-free. Unknown old tasks remain reserved because
no verified terminal evidence was found.

Production v3.4.7 browser acceptance: six blob PUT201, no upload failure labels,
actual recognition and HISTORY_RELOADED both passed. Evidence
production-multi.log; original failure remains multi-upload.log.

After releasing/re-entering the same anonymous visitor, own sidebar conversation
opened again; completed answer explicitly describes all six images, Stop hidden.
Desktop/mobile screenshots visually inspected: production-final-complete.png and
production-final-mobile.png. Test browsers closed; no task browser remained.
