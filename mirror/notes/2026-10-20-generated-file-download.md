# Generated file download: descriptor ownership gap

Status: local fix verified; public deployment and fixed-version browser acceptance remain with the integrating agent.

## Evidence and cause

On production v3.2.2, a task-owned anonymous Plus conversation generated `diagnostic.txt` using Python, containing the 22 bytes `DOWNLOAD_DIAGNOSTIC_OK`.
Clicking its rendered download text requested:

1. `GET /backend-api/conversation/{owned-conversation}/interpreter/download` → 200, `status: success`, `download_url`, `metadata.file_id`.
2. The rewritten same-origin `/backend-api/estuary/content` URL → 403 `resource_not_owned`.

The conversation guard was correct. Generated artifacts do not use the upload creation handshake. Their file IDs had never been claimed, so the storage guard correctly rejected the second request. A signed upstream URL alone must not authorize another anonymous visitor.

## Change and invariants

Only a successful exact interpreter download response for an already-owned conversation can introduce its file ID. The observer accepts a same-origin estuary URL with one valid file ID, and records it through the existing binding-aware book. The subsequent content route keeps its existing guard. Non-200/error descriptors, other routes, foreign origins, credentials, fragments and duplicate/malformed IDs introduce no ownership. Existing ownership cannot be stolen. No schema or deployment configuration changes.

Regression tests exercise the real ASGI router and ledger with synthetic upstream transport, including descriptor → exact bytes and another visitor's denial. This is not evidence of successful live download after deployment.

## Verification

Working directory: `mirror-mvp`.

```sh
PYTHONPATH=. /Users/Zhuanz/chat-mirror/carpool/.venv/bin/python -m pytest tests/test_generated_download.py -q
PYTHONPATH=. /Users/Zhuanz/chat-mirror/carpool/.venv/bin/python -m pytest tests -q
```

- Initial regression: 1 failed, descriptor 200 followed by own-file 403.
- Download and existing isolation focused suite: 80 passed.
- Full suite: 1218 passed in 88.57s; collected before adding the final HTTP-200/error-payload negative case. Final focused suite, including that case: 14 passed.
- An earlier root-directory invocation produced 1217 passed/1 failed because the subprocess test inherited `PYTHONPATH=mirror-mvp` after changing directory. Correct module working directory above passed; the failure was retained rather than hidden.
- Initial browser probes selected a sidebar link, then outdated assistant/link/button selectors; those runs are not download acceptance. The successful reproduction clicked exact visible text `Download diagnostic.txt`. Tests must observe a real browser download and compare bytes, not infer success from the descriptor.

Task-local evidence (Git-ignored) is in the dedicated download worktree `work/file-download/`: `red.txt`, `green.txt`, `full.txt`, `full-correct-cwd.txt`, and `repro-evidence.json`. Synthetic descriptor files contain signed URLs and remain restricted local artifacts, not source evidence to commit/share.

The background browser probe `repro.cjs` accepts `DOWNLOAD_TEST_BASE`, defaults to production, uses one anonymous Plus seat, and releases it in `finally`. It requires an actual download matching the exact 22-byte marker. Integration must run it against the isolated candidate, then production after release. No account migration, scheduler changes, or production mutations were performed by the fix agent. All task browser processes were cleaned up.

## Second independently observed blocker: preview download menu

After the ownership fix, candidate browser evidence showed a successful explicit GET of the signed URL returning all 22 expected bytes. The preview's `原始文件` menu item nevertheless carried the site's own `此功能未包含在当前套餐内` title and `pointer-events: none`. The action-menu scope allowed only conversation-management labels, accidentally disabling the generated-file save action.

The fix adds only the exact observed `原始文件` and English `Original file` labels to that menu's existing allowlist. API file ownership remains mandatory. Sharing, moving to projects, and account data export remain closed.

A local headful browser served the shipped guard stylesheet/script and matching portaled menu DOM. RED reproduced both original-file items blocked; GREEN verified both real pointer clicks, while sharing/project entries remained blocked and the click backstop rejected a programmatic Share click. Evidence: `work/file-download/menu-dom-red.txt`, `menu-dom-green.txt`. A fixture's first attempt lacked an explicit UTF-8 charset; the saved RED/GREEN runs include it. No production or candidate requests were made for this DOM test.

A separate real socket → curl_cffi → Upstream → OwnedStream → socket test delivered delayed 22-byte text attachments intact in both commercial and public modes, with an active binding. This did not reproduce a generic stream-lifetime bug. An earlier empty-body browser observation is not proof of server truncation; method and the request's purpose must be recorded separately.

## Main-agent integration and production verification

The fix and menu change were integrated in `v3.3.0` (d8630962). Production
`v3.3.1` (57c44984, additional durable-logging performance fix) was verified with
the same private test conversation: actual file-card preview button → Download →
Original file. Chrome emitted a native download event, completed the save, and the
22 bytes on disk matched the expected marker exactly. The test seat was released.
Evidence: main worktree `work/public-benefit/logbuffer-production-download-final.txt`.
The mirror suite at that release passed 1226 tests in 83.15 seconds.

Probe lessons: file cards may overlay their filename with an accessible
`Open preview of diagnostic.txt` button; click that actual control. A new chat may
briefly have a `/c/local:...` URL, which is not the durable conversation UUID.
Do not save it as a recovery link or operate the same page from two scripts.
A preview, descriptor HTTP200 or empty HEAD body does not prove native download.

## Live file cards before history

The browser can request preview metadata and file bytes as soon as the generation
or resume stream renders a structured card. History-only registration lets these
requests fail with `resource_not_owned` before the first history GET. The
existing bounded stream observer registers exact file pointers from completed
assistant/tool root messages of an already-owned conversation before it yields
the frame. It ignores prose, patches and incomplete file cards; the ledger
keeps the existing file owner if there is one. The download route does not
learn ownership from a failed request.

Using history as the only source avoids observing the stream, but cannot make
the first click work. Registering from the requested file ID would be immediate,
but would bypass isolation. The ASGI regression covers both send and resume,
preview and repeated byte downloads without reading history, plus denials for
another seat and for untrusted card evidence. It does not establish the exact
card payload in any customer conversation or validate production browser behavior.
No private browser state, signed URL or conversation identifier belongs in Git.
