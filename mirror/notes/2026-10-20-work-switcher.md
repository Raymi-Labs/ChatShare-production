# Keep Work unavailable in the English composer

The public mirror already injects the commercial policy and forces the initial
surface cookie to Chat. Fresh production Chinese DOM (`role=group`,
`aria-label=撰写器模式`) was correctly disabled. The shipped upstream module
also declares the English defaultMessage `Composer mode`; the policy matched
only the two Chinese labels and left that English variant outside its scope.

The patch adds one closed scope for that exact label, using the existing CSS,
keyboard/click guard and document cache fingerprint. It applies to Free/Plus/Pro
through their existing inheritance. No quota, API, identity or task logic changes.
This is UI enforcement, not a new server-side Work API security boundary.

Background headful fixture with the shipped guard: before the patch, mouse,
Enter and Space reached the toggle handler 3 times; after, 0 times, pointer-events
none and opacity 0.45. The independent Send control remained clickable in both.
The local fixture is interaction evidence, not a claim that the reporting user's
exact session or English production variant was reproduced.

Targeted checks: from mirror-mvp, `PYTHONPATH=. /Users/Zhuanz/chat-mirror/carpool/.venv/bin/python -m pytest -q tests/test_guard.py tests/test_history_retry_guard.py`.
Public staging and production evidence will be indexed in RELEASE_PLAN.md.
