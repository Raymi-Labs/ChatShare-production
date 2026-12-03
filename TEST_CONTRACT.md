# Public history affinity — approved behavior

User approved implementation and public production release on 2026-10-30.
Main Agent owns tests and implementation under the current no-delegation rule.

Blocking promises:

1. Valid live leases remain fixed. Released visitors prefer recently used historical
   accounts with processing headroom and occupancy at most minimum + 1.
2. Full, unhealthy or wrong-tier accounts cannot be allocated. With no eligible
   history, the existing traffic/task/seat balancing remains the fallback.
3. An old conversation resumes only on its original account. Failed admission
   preserves the current lease; running work cannot be displaced.
4. Capacity reclamation does not erase ownership. An authenticated anonymous
   browser can find its conversations across accounts on the public homepage.
   Files and other visitors' content are never included. Titles are escaped.
5. Queue reservations, seat concurrency limits and commercial behavior remain
   compatible. No automatic generation replay or identity replacement.

Proof: real SQLite regressions (including concurrent claims), HTTP tests,
full carpool suite, isolated public staging in daily Chrome, then exact-image
production identity, logs, database health and public browser smoke.

Boundaries: cookie loss cannot recover anonymous identity. Existing unknown
content is not guessed to be a conversation: task references and authenticated
mirror title reports supply that evidence. Native sidebar remains account-local;
the homepage history index provides cross-account discovery. No claim of measured
long-term retention percentage from a single acceptance session.
