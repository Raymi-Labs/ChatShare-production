# Recovery read budget incident

Observed by the main incident investigation: pending chat recovery polled every 30 seconds,
reading the same account/conversation repeatedly for each task. Real account reads returned
429 after earlier successful reads. Existing sidebar measurement documents a shared three
requests/minute read bucket (`app.py`, `LIST_WINDOW_REQUESTS`); the exact cross-endpoint
upstream bucket boundary remains unproven.

The recovery worker now reads at most one distinct resource per account per 90 seconds;
all owned tasks for that resource reuse that round's response. Different resources rotate,
so an old unfinished turn does not starve newer turns. Upload metadata is a per-task batch
and can still contain multiple file reads. Other accounts continue independently.

429 status and bounded numeric Retry-After are logged without response body, URL, account,
or credential. Recovery backs off 90, 120, 240, 480, then 900 seconds (or bounded Retry-After,
whichever is longer); success resets the failure count. Cooldown state lives with the pool
and resets on process restart. It reserves background headroom, but does not promise that
foreground traffic or another process cannot consume the upstream bucket.

No time-based task release was added. `finished_successfully` with `end_turn: false` is
still not completion; exact ownership and captured-turn semantics remain mandatory.
Existing explicit admin-maintenance stop behavior is unchanged. No user task is replayed.

Regression command (from `mirror-mvp/`):
`python -m pytest tests/test_public_recovery_throttle.py tests/test_public_chat_recovery_branch.py tests/test_public_benefit_mode.py -q`.
The first regression commit reproduces seven failures, including duplicate reads and
missing safe rate-limit errors. Main production acceptance is separate from these local tests.
