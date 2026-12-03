# Generated images denied at their first read

2026-10-20 production mirror v3.3.2: three low-frequency Plus browser
reproductions reached an image-generation tool result, then
`GET /backend-api/files/download/file_…` returned 403. This is distinct from
account concurrency 429 and authorization_unavailable.

The test visitor's own authorized history returned 200. Its mapping contained a
`tool` message with `status=finished_successfully`, `content_type=multimodal_text`,
and a structured `image_asset_pointer` part with `sediment://file_…`. The final
SSE capture confirmed that same complete message arrives as root-add `v.message`,
with `v.conversation_id`. No raw customer content or credential is needed for this
diagnosis. The server had generated the image; the mirror had never registered
its resource ownership, so the existing download guard correctly denied it.

The fix observes successful send SSE before client projection, plus successful
already-authorized conversation history. Only completed tool messages and the
measured image-part schema can introduce a file. Conversation ownership and
first-writer file ownership remain mandatory. User messages, textual JSON,
patches, foreign conversations, unsupported schemes and failed/in-progress tools
are not ownership evidence. The request-side guard and signed-content checks
remain unchanged. History observation also repairs previously generated images
when their owner opens the conversation.

Local regression evidence: `tests/test_generated_images.py`; related generated
file download, signed storage, upload isolation and research observer suites.
The original API-level test was RED (owner download 403); all focused tests are
GREEN after the change. Raw probe material is task-local, restricted and excluded
from Git. Production/browser post-fix validation remains the integrating main
Agent's responsibility; this note does not claim deployment or rendered success.

Verification commands (cwd `mirror-mvp`, project carpool venv Python):
- `PYTHONPATH=. python -m pytest tests/test_generated_images.py tests/test_generated_download.py tests/test_signed_download_isolation.py tests/test_public_benefit_upload_isolation.py tests/test_research_raw_observer.py -q`: **35 passed**.
- `PYTHONPATH=. python -m pytest tests -q`: **1248 passed / 82.09s**.
- A prior root-cwd invocation had 1247 passed / 1 subprocess import failure;
  retained as a harness failure, corrected cwd rather than changing the test.
- The captured real SSE replayed in 127-byte chunks through ClaimScanner and the
  new observer: one generated image attributed to its visitor, not another;
  outgoing bytes identical. Restricted raw capture removed after verification.
- Three pre-fix browser repros released their own seats; task browser processes
  verified zero. No production configuration or deployment performed by this fix.

Follow-up observer boundary: do not introduce transport failures for oversized
SSE events. The original ClaimScanner retains an 8192-byte tail without raising;
the research observer separately has an existing 1 MiB guard. The image observer
now skips ownership evidence for an oversized event, retains only separator-tail
state while discarding it, and resumes on the next complete event. It forwards
all original chunks unchanged, including oversized events. This does not change
research's separate guard or grant access from incomplete evidence. Four LF/CRLF
and transport-chunk boundary cases failed on the prior image observer and pass
with the bounded observer; focused image/download/research suites: 37 passed.

Sidebar observation limitation: pre-fix production probes already recorded
conversation-list/history 429s. The test script observes response status only,
not the application's internal history-rendering state; an absence of failed
HTTP statuses cannot prove the sidebar is healthy. The new image observer does
not alter list responses. Candidate sidebar failure is recorded separately;
current evidence does not establish a new regression or prove a root cause.
