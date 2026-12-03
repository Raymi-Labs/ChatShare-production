# Generated-file preview and download incident (2026-10-21)

Production reproduction used a new anonymous conversation generating a DOCX,
PDF, HTML and PNG with known content. DOCX preview showed a blank page at 66% zoom; PDF rendered.
HTML requested an isolated `codex-inline-visualization-<16hex>.chat.chatshare.tv`
frame, which the Flawless edge rejected during TLS negotiation. The existing
wildcard certificate covers that name; the edge server-name expression only
accepted MCP labels. Admit only the observed visualization label family, preserving
separate origins, Host forwarding, upstream TLS verification and default rejection.
No application capability expansion is needed for the existing public sandbox.

Clicking Download on DOCX exposed `Word （DOCX）` with our own disabled title and
`pointer-events: none`. The previous download fix allowed only `原始文件` and
`Original file`. Add exact original-format menu labels for Word, HTML, PDF and PNG;
keep sharing, project moves and account export blocked. Server-side file ownership
checks are unchanged.

Regression evidence:
- RED: `pytest tests/test_guard.py::test_generated_file_original_download_menu_stays_open tests/test_preview_edge.py -q`: 2 failed.
- GREEN: `pytest tests/test_guard.py tests/test_preview_edge.py tests/test_runner.py -q`: 62 passed.
- Headful background browser: `MIRROR_TEST_PYTHON=/path/to/python node tests/generated_file_menu.browser.cjs`: seven allowed labels clicked; Share/Move remained blocked, including programmatic Share click.

During DOCX diagnosis, the reported CSP hash mismatch was **not** proof
that the runner bootstrap is broken: its 11,598-byte script hashes to the exact
allowed `5OnC...` hash. The blocked `LnK72...` script is Cloudflare's separate
injection. Do not loosen CSP, add that hash, or rewrite the bootstrap based on
that console error. The runner module returned 200 and a blob worker started;
those observations do not establish successful DOCX rendering.

Public deployment, real native download bytes and post-TLS HTML rendering are
main-agent acceptance tasks. Local unit/DOM checks are not those acceptance results.

## DOCX root cause and fix

Real DOM inspection found the expected HELLO INCIDENT text already parsed into
`section.codex-docx-preview > article > p > span`. The blanket `article` removal
rule for old home suggestions hid that body. The 66% label is the zoom control,
not loading progress. Exempt only articles inside the observed DOCX preview
container; legacy suggestion articles and the whole home-suggestions block remain
hidden. No CSP, renderer, resource authorization or Work permission changes.

The headful DOM regression failed RED (`none != block`) before the change and
passed GREEN with visible DOCX body and both modern/legacy suggestions hidden.

The real production conversation also confirmed the CSS cause without server
mutation: the parsed article contained HELLO INCIDENT with computed display:none;
changing only the suggestion selector in the task browser changed display to
block and revealed that text. This is causal evidence, not deployed verification.
The task browser closed and the test seat was explicitly released afterward.

## Isolated non-default-port acceptance

The current F6 skybridge bundle preserves the port when prepending its dynamic
hostname, but its separate origin validator rejects every nonempty port and
compares `hostname` to the rewritten sandbox constant containing that port.
This prevented the candidate iframe from being created at all. Extend only the
exact observed validator shape, gated on the nearby original sandbox declaration,
to require the configured port and compare host (including that port). HTTPS,
credential rejection and dot-delimited hostname checks remain intact. Default
443 behavior is unchanged. Real Node execution: RED one failure; GREEN rewrite
and runner suites 45 passed. Wrong/no port, lookalike host, credentials and HTTP
remain rejected. Final real sandbox rendering remains a main-agent browser check.

## Main-agent public acceptance and release

v3.4.5 was deployed from f34a19218167819580fa7188629d724ce0de13d9
(image sha256:b480310387b6daed20c7b087eae762cfe3ea305d19ad5863b509f41b7fb24160).
Candidate and production real headful browsers rendered DOCX/PDF/HTML and saved
native downloads: DOCX 36593 bytes, PDF 26294 bytes, HTML 225 bytes. Candidate
PNG was 3009 bytes. A fresh production PNG was visible at 512x512 and saved
3084 bytes with the PNG signature; generated image tool output loaded at
1254x1254 after deployment. These are synthetic test files, not user content.
Production Pro replied after source revalidation appended credential version
41 to 42 while preserving binding 1. The invalid checkpoint rotation cause
remains unproven; recovery is not a claim that future session loss is prevented.

The initial combined production harness failed when closing the HTML viewer
after three successful downloads. Two later resume attempts timed out; a
diagnostic resume observed a history 429 and subsequently displayed the original
conversation. This does not establish that 429 caused both timeouts. Preserve
these failures; the fresh PNG test proves the download path independently, not
that all historical resume behavior is solved.

Fresh production log inspection also found ClientDisconnect at request.body().
This is a disconnected-client exception, not evidence of failed file decoding;
it remains a monitoring limitation and is not marked fixed. The full boot log
then found notion/icon_dark.png decode failures missed by a tail-only sample.
Do not use a truncated log tail to claim an absence of errors. The follow-up
patch admits exactly icon.png and icon_dark.png, retaining method/status/MIME
and ownership boundaries. Its regression was RED (2 failed), then GREEN
(54 focused tests). Primary v3.4.5 complete mirror suite: 1291 passed in 84.06s.

Evidence is local ignored work/incident-20261021/: production-all-acceptance.json,
production-png-fresh.log, production-imagegen-after.log, production-pro.log,
candidate-html-acceptance.json and final-mirror-suite.log. Screenshots contain
only synthetic conversations and are not committed. Borrowed test credentials
are removed from candidate after restoring the exact original production binding.
The temporary 19447 TLS listener/firewall exception was removed. Existing TLS
certificate and DNS remained unchanged. Edge backup is retained on Flawless at
/root/chatshare-incident-20261021/production-edge-before.conf.

Final follow-up deployed as v3.4.6, source
d484e2798cf5b04f4e038c2702f71ab47e82ed82, image
sha256:a2a58f20f629b3d50d618043d41f45ddba7335cd1b6c1b7c63c502aede0663ef.
Full final suite: 1295 passed in 85.14s. Candidate then production browser
decoded all four exact icons, including notion/icon_dark.png, at 256x256.
The final Pro admission was full (PRO_FULL), not a reply success; the latest
real Pro reply was after v3.4.5. Source revalidation/binding did not change
in the one-line icon follow-up. Final DB checks: quick_check ok, no FK errors,
production active 7 Free / 16 Plus / 1 Pro; candidate active zero. Final runtime
restart count zero; boot-log sample no decode failures, one ClientDisconnect.
The second temporary resource borrow was restored and candidate credential
removed. Rollback v3.4.6 preview passed; it points to v3.4.5, preserves live data,
and reports running tasks before allowing an explicitly acknowledged interruption.

Final v3.4.6 Plus real conversation returned expected PB_PERF_OK, HTTP200,
no Stop/Retry/Thinking controls at observation; seat released and browser closed.
