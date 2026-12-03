# Original Chrome upload and busy admission follow-up

User's existing personal Chrome reproduced the account-busy alert and a single
small image upload failing at POST /backend-api/files:429 after10.373s. The
mirror metadata classified upload_admission_timeout with upstream_status0.
This was local admission, not loss of the user's network connection. Pro had
four running records; authoritative history proved several exact captured turns
completed, while the oldest still reported async_status3/stream_statusIS_STREAMING.
No task is released based on age. Background recovery later released the three
confirmed terminal Pro records; the oldest remains tracked.

Two focused changes:
- Account generation admission (chat+research) and file I/O admission (upload)
  have separate bounded counters, each using the existing account_limit (default8).
  Maximum simultaneous admitted work is therefore8generation+8upload peraccount,
  per latest user authorization to raise concurrency. Existing upload10s admission wait remains.
  All task kinds still block idle lease recovery and retain ownership/recovery.
- A successful owned foreground history response reuses the existing exact-turn
  terminal oracle and durable finish outbox. It reads only local authority task
  references, never issues another upstream history request. Unfinished, wrong
  account/binding/turn tasks remain running. Authority failure preserves the history
  response and leaves background recovery responsible. The local lookup timeout
  is bounded1s; measured public latency must be recorded at acceptance.

RED: history-release1failed/4passed; upload-capacity3failed at admission. An
initial upload-test fixture lacked frozen account expiry; corrected before the
actual RED. A proposed rejected-request leak was ruled out by3passing checks;
production already releases definitive upstream400/429/503 responses.
GREEN before default increase: full mirror1322passed, site1221passed. After
default increase site1224passed/81.13s; candidate six actual PNG uploads, model
shape/color reading and conversation reload passed. Production v3.4.8 exact
74969dff0ec9c00af3b203554111f50fb2ae1632 uses the same candidate images.
Personal Chrome Plus image and text upload/read passed, including
CHATSHARE_UPLOAD_OK, blue/yellow shapes and history reload. Pro personal Chrome image/TXT reading and complete reply passed; service ledger
confirmed chat1/upload5 completed. Additional discovery during acceptance: source credentials return authenticated Pro HTML/API, but
the live checkpoint returns anonymous HTML while bearer API still authenticates.
A strict identity/plan/egress/history validation plus signed-in HTML check passed;
new credential version43 preserves version42 and its checkpoint, binding and
history. No checkpoint deletion or arbitrary task release. Initial standard
export job524 failed; it is not claimed successful. User-authorized temporary
Pro test seat belongs to the same browser identity and was released after final follow-up and history reload passed.
Final task ledger: Plus chat1/upload7 and Pro chat2/upload5 all completed.

Artifacts: ignored work/incident-20261021-original-chrome. No credentials,
customer messages or history payloads are included in this note. Serious final
acceptance follows docs/MANUAL_ACCEPTANCE.md and must use the user's active
personal Chrome; standalone browser results cannot replace it.


Evidence boundaries: startup navigation during mirror replacement briefly showed
502; fresh normal entry after restart worked. The full-site log still includes
upstream429, ClientDisconnect and denied non-core routes; no zero-error claim.
The Pro checkpoint/source HTML discrepancy is directly reproduced; the earlier
upstream event that changed its cookie is not proven. Recovery is a validated
credential-version update, not an automatic fallback to old cookies. Preserve
this distinction for future incidents. Chromium performance resources can hit
the default timing buffer: clear/increase it before measuring; lack of recorded
entries is not proof no request happened. Hidden duplicate main/composer DOM
must not override visible result evidence; use AX and visible controls.
