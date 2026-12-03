# ChatShare acceptance suite

Durable acceptance checks for the mirror, split by what each layer can actually
prove. The suite exists because every failure below was found after a "PASS"
that had only looked at something adjacent:

| Production failure | What would have caught it | Layer |
|---|---|---|
| A public vhost was pointed at the commercial mirror; 174 requests answered 400 for 9.5 hours | status + explicit `Host` header on `GET /` | L1 `entry-wall` |
| A 403 from the public site was re-raised as `RuntimeError`; 8.5% of sends returned 500 | send status and the semantic end of the stream | L1 `send-completion` |
| MCP `subscribe` returned 403 and deep research progress stalled | one scoped control POST and its status | L1 `research-subscribe` |
| ~16% of public sends ended the SSE stream with no completion frame | frame-level `[DONE]` / `message_stream_complete` assertion | L1 `send-completion` |
| The deep-research widget iframe rendered blank | iframe DOM, MessagePort handshake, CSP, reload | L3 |
| Sending seconds after load threw "account changed" locally, with no HTTP error | wait for identity/core-init responses, then require the send request to leave the client | L3 `account-timing-send` |

No check asserts on page body text. An earlier PASS in this project was a false
positive because the page's own sidebar and the typed prompt both contained the
keyword being searched for.

## Quick start

The repo venv is `/Users/Zhuanz/chat-mirror/.venv/bin/python`. Run from
`mirror/` so `tools.acceptance` and the `mirror` package are importable:

```sh
cd mirror
PYTHONPATH=.:.. /Users/Zhuanz/chat-mirror/.venv/bin/python \
    -m tools.acceptance.run --layer l1
PYTHONPATH=.:.. /Users/Zhuanz/chat-mirror/.venv/bin/python \
    -m tools.acceptance.run --layer l2
PYTHONPATH=.:.. /Users/Zhuanz/chat-mirror/.venv/bin/python \
    -m tools.acceptance.run --layer l3
PYTHONPATH=.:.. /Users/Zhuanz/chat-mirror/.venv/bin/python \
    -m tools.acceptance.run --layer all   # L1 -> L2 -> L3
```

`run.py` also works when executed directly (`python mirror/tools/acceptance/run.py`);
it inserts `mirror/` on `sys.path`.

Exit status is `0` only when no check failed. A layer whose documented
precondition is absent prints two explicit lines and is counted as skipped:

```
SKIP L1 reason=missing_env: MIRROR_E2E_EMAIL, ...
VERDICT L1 SKIP reason=... duration=0.00s
```

A missing credential is not evidence of a regression; a present credential that
fails the handshake is a `FAIL`, not a `SKIP`.

## Environment

Required for L1 and L3 (all four, otherwise the layer skips):

| Variable | Meaning |
|---|---|
| `MIRROR_E2E_EMAIL` | site login |
| `MIRROR_E2E_PASSWORD` | site login |
| `MIRROR_E2E_BASE` | site origin, e.g. `https://chatshare.tv` |
| `MIRROR_E2E_MIRROR` | chat origin, e.g. `https://chat.chatshare.tv` |

Optional:

| Variable | Default | Meaning |
|---|---|---|
| `MIRROR_E2E_HOST` | mirror URL netloc | explicit `Host` header for chat requests |
| `MIRROR_E2E_SITE_HOST` | site URL netloc | explicit `Host` header for site requests |
| `MIRROR_E2E_INSECURE` | off | `1` disables TLS verification (staging only) |
| `MIRROR_E2E_MODEL` | discovered / `auto` | send model; useful when the catalogue cannot be read |
| `MIRROR_E2E_SEND_PROMPT` | `Reply with exactly one word: pong` | L1 send prompt |
| `MIRROR_E2E_FIRST_BYTE_SECONDS` | `60` | L1 first-byte budget |
| `MIRROR_E2E_STREAM_SECONDS` | `180` | L1 total stream budget |
| `MIRROR_E2E_HEARTBEAT_SECONDS` | `15` (`mirror.app.STREAM_HEARTBEAT_SECONDS`) | keepalive interval |
| `MIRROR_E2E_RESEARCH_CONVERSATION_ID` | none | research parent conversation |
| `MIRROR_E2E_RESEARCH_MESSAGE_ID` | none | research tool message |
| `MIRROR_E2E_RESEARCH_SESSION_ID` | none | research session (with the two above) |
| `MIRROR_E2E_RESEARCH_CONVERSATION` | none | L3: open this existing research conversation instead of starting one |
| `MIRROR_E2E_CHROMIUM` | bundled build | L3: path to a Chromium/Chrome executable |
| `MIRROR_E2E_VENV` | `/Users/Zhuanz/chat-mirror/.venv/bin/python` | L2 interpreter |
| `MIRROR_E2E_L2_SECONDS` | `1200` | L2 per-suite timeout |
| `MIRROR_E2E_L3_LOAD_SECONDS` | `60` | L3 load/readiness budget |
| `MIRROR_E2E_L3_SEND_SECONDS` | `90` | L3 send-response budget |
| `MIRROR_E2E_L3_RESEARCH_SECONDS` | `240` | L3 research-turn budget |
| `MIRROR_E2E_L3_WIDGET_SECONDS` | `120` | L3 widget-frame budget |

Credentials are read from the environment only. Nothing is written to disk,
and `session.redact` strips the pass and cookie from every error path.

## L1: protocol E2E (seconds, no browser)

`session.py` performs the real handshake over plain HTTP:

1. `GET /api/session` for the CSRF token and site session cookie.
2. `POST /api/auth/login` with the configured password.
3. `GET /api/entitlements`, then `POST /api/entitlements/{id}/entry` for a
   one-time ticket.
4. `GET <mirror>/enter?t=...`, which redeems the ticket server-to-server and
   sets the signed `__chatshare_seat` cookie.
5. `GET <mirror>/`, which proves the pass is honoured and reads the per-document
   `data-binding` value managed sessions require on writes.

Checks and the failure each prevents:

| Check | Assertion | Prevents |
|---|---|---|
| `entry-wall` | unauthenticated `GET /` answers 401 JSON with `detail=请从 ChatShare 进入聊天`, `x-chatshare-denied: 1`; `Host` is explicit | a vhost answering 400 / the wrong service |
| `entry-document` | authenticated `GET /` is 200 HTML with real document structure and a binding | the pass not being honoured |
| `send-completion` | `POST /backend-api/f/conversation` is 200, first byte within budget, and the last semantic frame is exactly `[DONE]` or `type=message_stream_complete`; no error frame | truncated streams and a 403 re-raised as 500 |
| `send-heartbeat` | if the stream is silent for the interval, a `: chatshare-keepalive` frame arrives; if it was never silent, the check is an explicit `SKIP stream_never_silent` | a silent SSE being closed by an intermediary |
| `research-get-state` | scoped `get_state` on a discovered relation is 200 with no `isError` | the relation contract regressing to 403 |
| `research-subscribe` | scoped `subscribe` with exactly `{}` is 200 | the exact call that stalled deep research progress |
| `policy-denial` | `POST backend-api/share/v2/create` is 403 with `detail=此功能未包含在当前套餐` | a policy regression silently opening an account-level surface |

The completion check parses frames semantically on purpose: a raw substring
search for `[DONE]` matches `{"text":"[DONE] message_stream_complete"}`, which
is content, not completion. The parser is the same rule as
`mirror.app._send_stream`.

Research control needs a real relation (parent conversation, tool message,
research session). It is discovered from
`/backend-api/my/recent/deep_research_reports`, from an explicit conversation,
or from the three `MIRROR_E2E_RESEARCH_*` variables. If none exists, the two
checks print `SKIP ... reason=no_research_relation` rather than inventing IDs.

## L2: existing contract suites

`--layer l2` runs the exact three commands in `docs/DEVELOPMENT.md`, each in
its own process so the three `tests` packages cannot collide:

```sh
# business
PYTHON_DOTENV_DISABLED=1 PYTHONPATH=site:mirror:mirror/control \
  <venv> -m pytest -q site/tests tests/commercial_acceptance --tb=short
# control
(cd mirror/control && PYTHON_DOTENV_DISABLED=1 PYTHONPATH=.:.. <venv> -m pytest -q --tb=short)
# mirror
(cd mirror && PYTHON_DOTENV_DISABLED=1 PYTHONPATH=.:.. <venv> -m pytest -q --tb=short)
```

Baseline observed in this worktree on 2026-11-20:

```
business  231 passed, 1 skipped
control   274 passed
mirror   1644 passed
L2        VERDICT PASS checks=3 passed=3 failed=0 skipped=0 duration=121.01s
```

The runner never deselects tests and never uses `--no-verify`. It reports the
counts pytest actually printed and treats a non-zero exit code as a failure.

## L3: render E2E (headless, minutes)

L3 injects the seat pass obtained by `session.py` into a fresh, isolated
headless Chromium context. It never touches the user's own browser profile.

What it proves, and why a browser is required:

| Check | Assertion | Prevents |
|---|---|---|
| `document-load` | `GET /` is 200 in the browser | a broken entry in the real browser |
| `client-ready-before-send` | `/backend-api/accounts/check` and `/backend-api/models` or `conversation/init` were observed before any send | failure #6: sending before the local account store resolves |
| `account-timing-send` | typing and Enter causes a real `POST /backend-api/f/conversation`; 200 | the local "account changed" throw, which has no HTTP error |
| `research-trigger` | the composer menu is opened by a structural selector and the research item is chosen by `data-testid` / `data-value`; the turn reaches `/c/<id>` | a trigger that no longer exists |
| `research-widget` | the widget frame (`connector-*` or `app=chatgpt&deviceType=...`) exists and its document has real DOM | the blank 24px widget |
| `research-init` | an `init` message arrives over a `MessagePort` (recorded from both `window` messages and `MessagePort.prototype`) | the handshake that a `window` listener alone cannot see |
| `research-csp` | no `securitypolicyviolation` and no failed widget asset request | the widget's own assets being blocked |
| `research-reload` | after `reload()`, the widget DOM and handshake are back | the regression that started it all |

Explicitly not done in L3: asserting on page body text, clicking by visible
label text, or fixed sleeps where a response/condition can be awaited. The
menu item must expose a `data-testid`/`data-value`; if a build does not, L3
fails with the attributes it found. Set `MIRROR_E2E_RESEARCH_CONVERSATION` to
an existing research conversation to bypass the trigger while diagnosing that.

Playwright is a dev dependency. Install a browser once with:

```sh
/Users/Zhuanz/chat-mirror/.venv/bin/python -m playwright install chromium
```

If the bundled build is missing, L3 prints
`SKIP L3 ... reason=playwright_browser_missing` rather than pretending to pass.
`MIRROR_E2E_CHROMIUM` can point at a system Chrome; the launch is still headless.

## What this suite cannot prove

- **L1 cannot prove** anything a browser must execute: iframe DOM, CSP
  enforcement, the MessagePort handshake, or the client-local "account changed"
  throw. It also cannot prove that a vhost is correct for *every* public host;
  it proves the configured chat `Host` reaches the mirror.
- **L1 uses password login.** An identity that only accepts a mailed code
  cannot be used: the login answers `invalid_login` and L1 fails loudly rather
  than falling back to a browser or a mailbox.
- **L1 does not reproduce the browser's sentinel handshake.** The page performs
  `sentinel/chat-requirements/prepare` -> proof of work -> `finalize` before a
  send. The repository deliberately refuses to carry a guessed version of that
  shape (`mirror/mirror/candy.py`), so L1 sends the measured conversation body
  and lets the upstream decide. If the upstream requires the handshake, L1
  fails `send-completion` with the upstream status and a
  `sentinel_handshake_required` hint; that is a real blocker, not a silent
  pass. Do not add a guessed PoW/request shape to make it green.
- **L3 cannot prove** the account's own health beyond the responses it observes,
  the user's real Chrome profile/network, or performance. It submits a real
  generation and a real research turn; those consume the account's quota.
- **L2 is synthetic.** It proves the repository's contracts, not production.
- **Without credentials**, L1 and L3 skip. L2 is then the only evidence, and it
  says nothing about the deployment.
- This worktree was not deployed and no production credentials were available
  in the session that built the suite. The L1/L3 logic was exercised against a
  controlled local HTTP/browser harness, including injected defects; the live
  assertions remain unrun until credentials and a deployment are provided.

## Falsification

`FALSIFICATION.md` documents the exact one-line revert for the three
highest-value invariants, the targeted test, and the real result of executing
the revert in a scratch copy. All three were verified red on 2026-11-20.
