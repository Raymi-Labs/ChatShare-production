# Pro session and Work incident

## Session refresh protection

The main agent's production probes found the same credential version's source bundle authenticated the expected Pro account, while the durable checkpoint returned `RefreshAccessTokenError` and signed-out HTML. This establishes checkpoint divergence, not the historical response that originally caused it. Original checkpoint is retained; operational recovery uses a fully validated same-account credential version, not deleting checkpoints or falling back on generic failures.

The reproduced code defect: both direct token refresh and proxied `/api/auth/session` learned Set-Cookie before inspecting the JSON result. A 200 response containing an explicit error and a nonempty accessToken was accepted as a usable token and positive session rotation was persisted. Regression: 5 failed, 1 passed before the fix.

Fix: defer proxied session cookie learning until its buffered JSON is read; reject positive session-family updates on explicit session error, and reject its accessToken. Honor deletion/expiry, retain other cookie families, and preserve the existing successful cold-session rotation (empty AT without explicit error). No resurrection of deleted/revoked cookies, no automatic use of captured credentials on failure. This prevents the reproduced poisoning mechanism; it does not prove that mechanism caused every historical logout.

Targeted verification: `PYTHONPATH=. /Users/Zhuanz/chat-mirror/mirror-mvp/.venv/bin/python -m pytest -q tests/test_session_error_checkpoint.py tests/test_upstream.py tests/test_cookie_checkpoint.py` (cwd mirror-mvp): 30 passed. Covers direct and proxied session responses, persistent restart, successful rotation and explicit deletion.

Main-agent follow-up probe: retained credential v44 checkpoint `/api/auth/session` returned HTTP 200, `RefreshAccessTokenError`, one positive session Set-Cookie and no deletion. Its guest HTML also emitted one positive session cookie. Fully validated v45 source returned no session error, two positive session cookies and signed-in Pro HTML. This confirms the failed session response actively reissues positive session state; historical initial divergence remains unproven.

Full mirror regression after auth fix: 1335 passed in 86.83s.

Integration caught an initial proof gap: `app._read_bounded` consumes `Upstream.stream()`, not `read()`. Added that exact caller to regression (3 failed before follow-up), then deferred session cookie learning at completed stream consumption too. Session-only inspection buffer is capped at 1 MiB; oversized/interrupted bodies cannot commit rotation, and ordinary chat/SSE has no buffer. Direct/read/bounded, interrupted/oversized plus guard/policy focused suite: 111 passed.

## Work

Main agent's signed-in production Pro DOM: Work and Chat are buttons in `[role="group"][aria-label="Composer mode"]`, both already have computed pointer-events none and opacity .45 in v3.4.9. The reported pointer bypass was not reproduced. No guessed selector added.

A concrete existing gap remains: pointer-events does not stop a focused control's keyboard handler. The guard now shares its existing closed-control decision between click and activation keys (Enter, Space, arrows, Home/End); Tab/Escape remain available. The same scope logic leaves Chat input and Deep research controls untouched. Do not re-enable the Chat half of the mode switcher: the documented alternative upstream build toggles the entire parent when Chat is clicked, switching to Work. Keeping the whole switcher inert follows that previously measured behavior. No Work generation or X-credit operation was triggered.

## Main integration and production evidence

Released immutable `v3.4.10`, SHA `2c193eba424419ab2971a89acf5e2899452fe10c`; mirror image `sha256:ed4202aee5d77bc8d1b69d9720a3cd4d58533898886fe5ec4bc9ba4ad0f2e0d9`. Site/worker remain v3.4.9, no schema/runtime/DNS changes. Production backup: `production/releases/v3.4.10`; rollback tool preview verified; rollback never restores old DB.

Full integrated mirror suite: `PYTHON_DOTENV_DISABLED=1 PYTHONPATH=. /Users/Zhuanz/chat-mirror/mirror-mvp/.venv/bin/python -m pytest tests -q` from `mirror-mvp`: **1348 passed /86.21s**. Earlier full run had a test regex dependent on the old anonymous click handler and a root-cwd subprocess import failure; fixed extraction without removing assertions and reran from the module cwd.

Existing personal Chrome, background GUI evidence:
- Independent public candidate: actual Plus answer, same conversation retained after refresh; Work mouse/Tab+Enter/Space/ArrowRight stayed Chat. Missing binding navigation returned document_upgrade_required; withdrawing candidate test account produced accurate authorization-expired banner, not seat_changed.
- Production Pro: signed-in actual English Composer mode; mouse and keyboard attempts stayed Chat, Work grey. Uploaded TXT; correct file-only verification phrase was available on conversation refresh. Follow-up chat returned live without refreshing; another reload retained both replies, no login or binding banner.
- Important failure retained: first uploaded-file answer stayed responding for over60s despite task completion around6s. Refresh recovered the correct answer. Later successful live continuation does not explain or erase the first failure. Cause remains unproven; future reproduction needs per-request client stream/WS correlation. No guess-based retry or credential fallback added.
- Final read-only source and persisted checkpoint both independently returned signed-in Pro HTML, matching account and error-free session at credential version45. Earlier v44 snapshot retained.
- Production mirror restarts0, DB schema32/quick_check ok/FK0. Unrelated existing ClientDisconnect on request-body read, history429 and WS502/1011 remain in the log window; no claim of zero errors.
- Screenshot's exact43-minute task cause cannot be established retrospectively because the old missing/mismatch reasons were merged; no such long task was fabricated or declared recovered.

Evidence directory (ignored): `work/pro-work-seat-incident-20261021/`: mirror-final-tests.log, build.log, candidate-deploy.log, production-deploy.log, production-health.log, pro-final-probe.log, production-pro-upload-continuation.png, production-errors.json, production-exceptions.json, rollback-preview.log, cleanup.log. Candidate borrowed account restored to original binding and credentials removed from candidate. Temporary test seat released only after no running tasks; history retained. Task Chrome tabs closed; original user tab/browser preserved.
