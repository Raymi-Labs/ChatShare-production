# Public history continuity

Baseline: v3.4.40 / 805d1dc5, isolated branch fix/public-history-affinity-20261030.
Scope: public-benefit site allocation, own-history index, additive schema;
no commercial allocation, account/proxy transfers or running-task migration.

1. RED: history allocation and isolated history index regressions.
2. GREEN: visitor-aware selector, safe title persistence, homepage history.
3. Verify related and full suites, stage immutable image, Chrome E2E.
4. Deploy only production public site; preserve mirror/worker and rollback image.

Current: LIVE. RED reproduced (5 failures, 1 existing pass), focused GREEN10;
full carpool1318 and mirror1461 passed, exact-SHA CI41067168143 signed/verified.
v3.4.41 / f636a353c1dad75ef1603a6b9d6259a5dd94284d deployed site-only.
Staging and public production daily-Chrome release/reenter/continue/history
passed. Desktop/mobile screenshots in ignored work/public-history-affinity/.
Test resources released; mirror/worker unchanged; rollback data retained.
User approved observable behavior and scoped normal release; no subagents.
