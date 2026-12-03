# get_state launcher schema compatibility

## Cause and evidence

Existing local Chrome network observation (`work/incident-20261019/baseline-warm/observation.json`)
records `get_state`, arguments containing only `session_id`, and top-level keys
`app_uri, conversation_id, launcher_host, message_id, method, params`.
The response is HTTP403 with `x-chatshare-denied:1`: local denial, not an upstream
403. The previous `research.authorize` accepts exactly five keys and therefore
rejects this additional metadata before relation validation.

Read-only inspection of already-loaded static browser script
`/cdn/assets/956483.07130e2eed.js` confirms the call builder sets
`launcher_host:"chatgpt"`. This establishes the permitted enum; the original
network probe saved key names only, not its runtime value. No credentials,
request payloads, new login, profile, browser or production change is required.

## Minimal change and boundaries

Retain all five required keys; accept only the optional `launcher_host` string
equal to `chatgpt`. All other keys, types and launcher values remain denied.
An omitted launcher field remains compatible with the earlier schema.
The field grants no authority: trusted creation, current binding, conversation,
tool, session, report and tool-allowlist validation remain unchanged.

## Verification

Working directory: `mirror-mvp` in this worktree. Python runtime is the main
repo's existing `.venv/bin/python`; run with `PYTHONPATH=.` and pytest flags
`-B -m pytest ... -q --tb=short -p no:cacheprovider -o addopts=`.

- RED: `tests/test_research_launcher_schema.py`: 2 failed,23 passed in0.13s.
  Both intended failures: valid metadata rejected by authorize and ASGI route403.
- GREEN: that file plus `tests/test_final_research.py`:44 passed in0.12s.
  Includes required-field omissions, malformed launcher metadata, unknown keys,
  foreign session/tool/seat, rebind, unknown tools, and early Gate denial.
- ASGI uses synthetic upstream: success means the authorized call reaches the
  mock Gate with HTTP200, not proof that the production report/control works.
- Full mirror regression: `tests -v` with `-o faulthandler_timeout=40`:
  **1018 passed in70.00s**. Initial quiet run stalled without output for over
  two minutes and was terminated; verbose diagnostic rerun completed. No test
  was removed, skipped, loosened or modified to obtain that full result.

Public deployment is not authorized/performed here. Browser evidence from the
accessible existing profile is not equivalent to the user's original screenshot
conversation/profile. This patch alone does not prove grey-bar or speed closure.
