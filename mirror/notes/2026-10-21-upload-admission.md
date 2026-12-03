# Parallel upload admission contention

The main agent reproduced six small PNG uploads on v3.4.6: file handshakes
returned 200, but two owned blob PUTs returned local 429 before upstream dispatch.
Other blob transfers and processing completed. Every upload phase competed for
account capacity and immediately rejected Busy, so ordinary parallel attachments
could fail without any upstream upload error.

`upload_admission.start_upload` waits at most 10 seconds of admission contention,
retrying only explicit local Busy responses every 250 ms with the same task ID.
An in-flight authority RPC retains its existing three-second timeout; total wall
latency may exceed the contention deadline by that final bounded RPC. No upstream
request is retried. Chat Busy, account capacity and ownership checks are unchanged.
Both upload entry paths report `capacity/upload_admission_timeout`; chat reports
`capacity/account_task_busy` through existing sanitized decision logs.

Before waiting, the blob path caches its body as the transport already does;
otherwise disconnect polling could consume an ASGI body frame. Disconnect or
cancellation before upstream dispatch releases any admitted task as failed. A
cancelled admission RPC finishes under shield, with a callback to release a
late successful admission even if cancellation is repeated. Authority errors are
not retried. An RPC whose server result is unknown remains the existing protocol
limitation; this patch does not invent evidence of completion.

Verification: `python -m pytest tests/test_upload_admission.py -q` passes 10 tests:
injected deadline, same identity, concurrent capacity preservation, cancellation,
disconnect, authority failure and actual handshake/processing route dispatch.
Related public mode/upload/recovery/transfer/rejection/observability suites passed
69 tests before the final three additional tests were added. Public multi-file
browser verification belongs to main integration and is not claimed here.
