# Conversation resume response contract

Production v3.4.0 StartedAt 2026-10-20T10:48:31.405Z log audit found
`POST backend-api/f/conversation/resume`: upstream 200 `text/event-stream`,
but local response plan JSON, causing JSONDecodeError and client 502.
The same failure existed before this release. Main conversation sends could
complete successfully while reconnect failed.

Only this exact successful POST route now selects SSE. Existing resource ownership,
binding fences and mandatory event credential screening remain in the proxy.
Resume is an observation of existing work, not a new task admission or completion oracle.
No task state or per-account processing limit is changed.

RED: two regression tests failed (JSON instead of SSE, real ASGI response 502).
GREEN: response routing, owned resume, cross-visitor rejection before egress,
credential screening, no new task admission and existing task recovery: 55 passed.
Real production reconnect remains a release smoke requirement.

Separate pre-existing observations, outside this patch:
- `images/ecosystem/apps/*/icon.png` currently hits TEXT decoding and 502.
- ClientDisconnect while reading request.body is logged as an ASGI 500 before
  upstream dispatch; this is not evidence of a failed upstream generation.
