# Chat exchange and session core

`utils.chat_sessions` implements the persistent authorization boundary for separately delivered Plus and Pro entitlements. It retains website login and now has a four-hop HTTP entry in `gateway.chat_entry`; paid upstream HTTP authorization is integrated by `gateway.chat_access`. Paid and temporary trial mounts use the same live HTTP/WebSocket session boundary. The trial entry selects the grant tier and does not allocate a formal Seat.

Configure `CHAT_WEBSITE_ORIGIN`, `CHAT_PLUS_ORIGIN` and `CHAT_PRO_ORIGIN` together, for example `https://chatshare.test`, `https://plus.chatshare.test` and `https://pro.chatshare.test`. All must be HTTPS origins without credentials, paths, queries or fragments. Plus and Pro must be the corresponding website subdomains. An incomplete or invalid configuration fails startup; all three empty disable entry. `configs.chat_hosts` derives from this validated server configuration. Hosts match exactly; unconfigured ports, suffixes and hosts cannot select another account. HTTP entry reads the actual Host header and never uses Forwarded/X-Forwarded-Host to select destinations. Terminate TLS at the application or a trusted reverse proxy that preserves the configured Host; do not publish plain HTTP entry.

The three entry points are:

- `issue_exchange(sid, entitlement_id, target_host, browser_nonce, now=...)`: the authenticated website supplies its registered device session and the selected entitlement. The target browser's flow nonce must contain at least 32 characters and must be generated with sufficient entropy by the HTTP layer. A valid request returns a random 256-bit opaque code, valid for strictly less than 60 seconds and no longer than the website device's lifetime.
- `consume_exchange(code, target_host, browser_nonce, now=...)`: the target host obtains the nonce from its protected flow cookie, not an attacker-controlled substitute. One SQLite transaction checks the current authorization, inserts a new random chat session, and consumes the code. Concurrent processes can produce only one successful session. An insertion failure rolls back consumption so the original flow can retry.
- `authorize_session(secret, host, now=...)`: every request/message reads a consistent snapshot of user status, registered device revocation/expiry, password version, the selected paid entitlement, and the delivered seat's stable account ID and generation. It returns only stable user/entitlement/account identifiers, tier and generation. A rotated upstream credential retains the same account/generation; rebinding invalidates prior chat sessions.

The module creates its exchange, session and socket-reference tables idempotently in the existing fleet database. Only SHA-256 digests of high-entropy exchange codes, chat secrets and flow nonces are persisted. No upstream token, website password, email or permanent seed is included in the returned authorization context. Invalid authorization returns `None`; database faults raise an anonymous `StoreError` and must never trigger a permissive routing fallback. Consumed exchanges are removed; expiry is enforced synchronously even without physical cleanup.

HTTP entry follows `/chat/enter/{entitlement_id}` on the website → `/chat/start` on the selected chat host → `/chat/authorize` on the website → `/chat/consume` on the chat host. Website steps require the signed current website login and a live registered sid; legacy cookies without sid require login again. Enter explicitly activates the selected formal Seat, while authorize verifies its current eligibility without changing tiers. The target sets `__Host-chatshare-flow` for 60 seconds; consume requires that cookie and sets `__Host-chatshare-session`, clears the flow cookie and returns 303 to the clean chat root. Both cookies are Secure, HttpOnly, SameSite=Lax and host-only with Path=/.

These GET navigation hops allow absent Origin headers (normal top-level redirects) and only configured website/appropriate chat origins when supplied. Cross-site Fetch Metadata is rejected. They do not implement a credential-changing POST API. All handler responses, including validation and storage errors, carry no-store/no-referrer, with no third-party content. An outer `/chat/` boundary also protects method/unknown-route errors, removes inherited CORS headers, and prevents these requests from reaching the upstream catch-all. Uvicorn access logging removes query strings for `/chat/` paths, including the code and nonce. Reverse-proxy/access logging outside Uvicorn must apply the same path-only rule before enabling entry.

The paid HTTP boundary uses the actual, single Host header and the opaque Chat cookie on every request. Writes require the exact Chat Origin, including scheme and port; sibling origins and forwarded host/proto substitutes are not trusted. A supplied Origin on reads must also match. Authorization rechecks sid revocation, entitlement expiry and seat generation. Account selection resolves the current credential by stable account ID and never rewrites the user's legacy `seed_map` binding. Plus and Pro requests can run concurrently in the same browser. HTML at the bare Chat root and `/api/auth/session` project local user/entitlement identities without upstream AT/ST/RT, private user/workspace identifiers or the permanent seed.

A request ContextVar spans the full ASGI response and resets even after exceptions; AnyIO threadpool calls inherit it. Its paid conversation owner is derived from stable user ID plus entitlement ID. Trial contexts resolve the registered user seed internally, preserving the original grant/reservation/task owner; that seed never enters the browser cookie or URL. Generated conversation ownership is written atomically to the existing SQLite `conversations` table; the account column holds a stable account ID for these owners. Readers filter by current entitlement and account; unknown stream IDs cannot overwrite an existing different owner. Legacy history is not automatically adopted by the new entitlement. Successful paid Chat PATCH requests now synchronize title/archive/visibility to SQLite, scoped to the same owner and stable account. Canonical and backend-alt PATCH paths share this handler. A non-2xx upstream response leaves local metadata unchanged. Hidden rows are retained as ownership tombstones and excluded from lists/detail access; neither a late stream nor another entitlement can reclaim them. Additive `conversations.is_archived` and `is_visible` columns default existing rows to unarchived/visible. A local metadata write failure returns an explicit 503 rather than claiming the sidebar was synchronized; retrying the authorized mutation can converge it. Real browser behavior remains a separate acceptance step.

When host mode is enabled, old seed browser requests cannot access backend-api/backend-alt on the website or select an account on the Chat hosts. Public connector static documents retain their existing anonymous path, only for a configured Chat parent. Authenticated responses are no-store and remove wildcard CORS. Paid WebSocket connections use the host-bound relay described below; website, connector and unrecognized socket paths remain rejected with code 1008. Real upstream/browser rendering and connector bridge authorization require separate browser evidence. The paid GPT Remix data route returns a local reference-table session/user projection rather than the captured historical sample's private identity or a token from a browser cookie. Its local user and selected plan match `/api/auth/session`; it does not establish full real-browser GPT loader compatibility. Paid account status resolves the current entitlement/account without consulting the legacy seed binding or exposing credential fragments. Paid self-switch always returns 403 with administrator-confirmation guidance; it cannot create a legacy binding or move the formal Seat. Website-host requests to these paid companion surfaces cannot fall back to legacy seed authorization.

Paid `GET /backend-api/celsius/ws/user` returns only a local `wss://<chat-host>/backend-api/celsius/ws-relay/ref/<opaque-reference>` URL. The upstream capability, including private user and verification parameters, stays in the server-only SQLite `chat_socket_refs` row; its opaque reference and Chat session are stored as SHA-256 digests. The adapter accepts only the configured upstream WSS authority and does not follow redirects. Malformed and unsuccessful upstream advertisements return an anonymous 502 instead of exposing the original body. References expire with their owning Chat session; expired rows are removed on the next issuance. Protect the fleet database as a secret-bearing store.

The WebSocket handshake requires the exact configured Chat Host, a single matching Origin, its host-only opaque cookie and a reference issued to that same Chat session. Another device, entitlement or host cannot use it. Each outbound and inbound frame rechecks live session authorization; a one-second timer also checks idle connections, meeting the five-second revocation target under normal event-loop scheduling. Device logout/revocation, entitlement expiry, account health changes or seat generation changes close the affected socket with 1008. Reconnection reuses the same reference while its owning session remains authorized, including after five minutes; every handshake still rechecks live authorization. The selected stable account ID resolves its current credential, proxy and browser fingerprint. Reconnection and disconnect do not submit a new billable generation.

Client commands remain limited to the observed Celsius pubsub envelopes; Work/unknown commands and binary outbound frames are refused before forwarding. Known foreign conversation UUID topics are rejected, but unknown topics and incoming resource ownership are not yet fully mapped. These tests do not establish full WebSocket topic isolation, nested research-widget socket URL rewriting, or real upstream/browser behavior; those require separate protocol and browser proof.

## Public frontend assets and continuation checks

`GET/HEAD /cdn/assets/*` and `/assets/*` with an allowlisted static extension use
the anonymous official CDN transport. They do not need a Chat session and retain
the CDN browser cache policy. Private HTML, account APIs and conversations retain
`no-store`; API paths containing the word `assets` do not bypass authorization.
JS/CSS use the existing rewrite path. SVG/font/wasm bytes are preserved on both
cold and cached responses. Server cache limits are 128 MiB total and 16 MiB per
entry, in addition to the 2,048-entry limit. Versioned resource URLs handle updates.

The stylesheet recovery script captures per-link `load` and `error` events before
the stylesheets are parsed. Only an actual error or a loaded empty sheet receives
one retry. A request still pending after ten seconds keeps running and shows a
loading notice; it is never cancelled by the timer or another stylesheet's failure.
The notice clears whenever the root stylesheet succeeds, including a late retry.
Recovery does not reload the page or replace the conversation draft. Verify from
the repository root:

```sh
python -m pytest -q tests/test_chat_ws_sessions.py tests/test_history_continuity.py tests/test_chat_stylesheet_recovery_browser.py
```

The browser check uses background headful Chrome on macOS and real slow responses.

### Continuation checks

Work classification is metadata, not a history-response cache. The gateway
coalesces concurrent classification reads and retains verified Chat origins for
five minutes, scoped by credential, upstream, workspace and conversation ID.
A successful generation stream from an already approved Chat request can supply
that proof for its returned conversation ID. Client-provided IDs alone cannot.
Ownership, expiry, quota and model checks still run on every generation; unknown
or expired proofs require upstream verification. Empty speculative composer
prepares return a local nonce without generation or quota reservation.

## Temporary trial entry

With configured Chat domains, the Dashboard uses `/chat/enter/trial`. The existing four-hop flow selects Plus or Pro from the authenticated user's persisted grant. The internal entitlement marker `trial` has generation zero and never creates `entitlement_seats`, checkout Holds, or a legacy account binding. Pool selection shares the existing healthy/Memory-ready/non-exclusive predicate; shared accounts may be full. Exchange consumption rechecks eligibility, so selling a mount as exclusive between navigation hops cannot establish a new trial session.

A trial Chat session retains its original stable account ID. Request/message authorization still checks the website sid, password version, active user, grant tier and current account health. Exhaustion or a later purchase does not revoke the original task's access; new generations explicitly reserve from the existing trial ledger and reject previously purchased users. Paid contexts bypass trial accounting. The durable task attaches the same reservation before the upstream generation call, and transactionally rechecks identity, grant tier, account readiness, exclusivity and intervening purchase. Temporary mounts do not overwrite a paid or legacy binding.

Original research recovery now uses the trial-aware `experience_runner.bound_request` bridge, requiring the original account as well as the owner. The single `store.reserve_trial` SQL predicate supports Plus and Pro and atomically rejects an intervening purchase. These shared-file bridges are integrated; their automated success does not establish real browser/official research delivery. The host test exercises the real enabled app, website login, four-hop cookies, HTTP generation and WS revocation against a synthetic remote transport. Real browser/official upstream verification remains separate.

Local verification, from the repository root with its Python environment:

```sh
env PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -o addopts= -q \
  tests/acceptance/chatshare/test_tc_007_chat_sessions.py \
  tests/acceptance/chatshare/test_tc_007_chat_http.py \
  tests/acceptance/chatshare/test_tc_007_chat_gateway.py \
  tests/acceptance/chatshare/test_tc_007_chat_companions.py \
  tests/acceptance/chatshare/test_tc_007_chat_ws.py \
  tests/acceptance/chatshare/test_tc_008_trial_host.py tests/test_trial_chat_sessions.py \
  tests/test_chat_ws_sessions.py tests/test_ws_relay.py \
  tests/test_chat_sessions.py tests/test_chat_entry.py tests/test_chat_access.py tests/test_chat_companions.py
```

The tests use synthetic accounts and isolated SQLite databases, including four independent processes racing to consume one code. No network service, secret file or production database is required.

## Composer initialization recovery

The browser guard waits for valid model and conversation-init responses before
allowing a submit. It finishes reading its small response clone before returning
the Response to the official client: aborting a consumed request must not cancel
the guard's reader and falsely lock the composer. Generation streams are unchanged.

Only same-origin model GET and conversation-init GET/POST requests retry transient
network failures or HTTP 502/503/504, at most twice (400/800 ms waits). Replays keep
the original method, body, credentials and abort signal, and the official client
consumes the recovered response. Authentication denials and message submissions
are not retried. Persistent failures still retain the draft and show an error;
initialization success is never fabricated from cached private state.

Regression command:

```sh
env PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q -o addopts= tests/test_chat_ui_readiness.py
```

This covers post-read abort, transient initialization failure, connection reset,
persistent failure, auth denial and no replay of generation requests.

## Private completed-history reads

`gateway.history_reads` handles only exact GET detail paths
`backend-api/conversation/<UUID>` and `backend-api/conversations/<UUID>`, including
backend-alt aliases. Ownership, current entitlement and account authorization
still run before a cache lookup. The key includes owner, stable account, session
generation, upstream, endpoint and query. This is separate from the shared static
and account-level `resp_cache`.

Only a matching, classified Chat response with `async_status: null` and a current
assistant node explicitly finished with `end_turn: true` is retained for five
minutes. Polling, pages without a completed current node, unknown schemas, running research and errors
are not history snapshots. The cache is memory-only, capped at 256 entries / 32
MiB / 4 MiB per entry. Every hit is rewritten for the current request and returned
with `Cache-Control: no-store`; `X-History-Cache` reports miss/hit/coalesced/cooldown.

Conversation mutations invalidate that owner's affected conversation before the request and
again after the complete response, including stream cancellation. Bulk mutations
invalidate all of that owner’s snapshots; starting a new chat preserves older histories. Active writes
prevent snapshot publication; pre-mutation reads cannot repopulate the cache.
Concurrent identical reads share one upstream request. A successful detail read
also establishes the existing five-minute Chat-type proof, avoiding a redundant
classification GET when continuing the conversation. Work and ownership gates
remain independent of this proof.

A real upstream 429 stays a 429 with its original error body. Its `Retry-After` is
normalized to positive delay-seconds, including the actual feature-protection
window when enabled; valid long upstream waits are never shortened. Without a
usable hint or protection window, duplicate suppression lasts five seconds. This
is a retry floor, not a promise that the upstream will recover then. Cooldowns
include the normalized endpoint: singular and plural detail APIs are independent,
while backend-alt aliases of the same endpoint share a cooldown. The paginated
detail API uses its own `history_paginated` protection family; a plural-only 429
must not block a working singular fallback. Existing persisted `history` cooldowns
are retained until their original expiry and normal successful recovery probe;
there is no migration or global reset. Account-wide and manual restrictions remain.

On a canonical `/c/<UUID>` page, a same-origin exact detail GET returning 429 or
503 with a valid wait shows a manual recovery notice outside the official app
root. The notice survives the app returning to `/`; expiry only enables
“重新打开此会话”. Only a user click navigates back to that conversation through
normal session, ownership and entitlement checks. A successful same-conversation
detail fallback removes the obsolete notice. Another conversation's success does
not. Closing the notice, leaving the page or opening another canonical conversation
cleans up its timer and navigation listeners. No history or generation request is
automatically replayed; errors never become successful empty conversations.
Out-of-band edits on the official account may take up to five minutes to appear;
in-mirror edits invalidate immediately. An unseen history still needs a successful
upstream read, so this does not promise availability during an upstream outage or
account-wide rate limit.

Verification from the repository root:

```sh
env PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -o addopts= -q \
  tests/test_history_reads.py tests/test_silent_degradation_observability.py \
  tests/test_work_policy.py tests/test_conversation_shape_gate.py
```

## Official streamed identity queries

Official pages can deliver identity twice: `client-bootstrap` and later
`window.__REACT_QUERY_CACHE__` hydration statements. Rewriting only the former
leaves the official client comparing a local workspace to an upstream workspace;
its account-change handler then reloads the page indefinitely, with the profile
name changing between the two identities.

`gateway.streamed_bootstrap` removes both the promise declaration and resolution
for the observed `user`, `account-status` and `account-optimized` SSR queries.
The official client then uses its existing API query functions, whose responses
are projected to the same local identity as bootstrap. Other queries, including
model preloads, and the shared static-asset cache remain intact. This applies to
Plus, Pro, shared and exclusive pages through the same HTML rendering path.
The transform parses statement boundaries without executing upstream JavaScript;
an incomplete identity statement fails closed before HTML delivery.

Regression from the repository root:

```sh
python -m pytest -q tests/test_streamed_identity_bootstrap.py \
  tests/test_owner_identity_scrub.py tests/test_frontend_sync.py
```

### Classic Chat for accounts enrolled in the merged web app

Some upstream accounts now receive the merged Work application at `/`, even with the Chat preference cookie. When that exact bootstrap shape is detected, the server requests the same account's `/gpts/mine` page, which the official routing manifest retains in Classic. It revalidates the account, user and access-token expiry, then prepares Classic's conversation landing route. It does not copy another account's HTML, session or feature gates. An unexpected loader shape fails closed instead of exposing a personal page. Cache and credential-generation boundaries remain account scoped.

`tests/test_frontend_sync.py` checks account revalidation; `tests/test_classic_frontend.py` checks the landing route and streamed-frame delimiter. A real browser check is required when the upstream routing or bootstrap structure changes.

### 2026-09-24 入口预加载边界

Dashboard 保留公共静态资源预取和服务端准备，不再预渲染带授权交接的入口。真实点击与推测导航并行会覆盖单个临时 nonce Cookie，导致 `/chat/consume` 返回403。只有用户实际点击进入授权链；所有档位一致。回归：`node tests/chat_preparation_assets_only.cjs` 验证资源仍预取、预加载不访问登录入口、点击只进入一次。

### 2026-09-26 安全复用已有页面

Dashboard准备接口新增短期签名`prepared_url`，它绑定网站设备、目标域名和权益，本身不能登录。`prepare_only=1`的推测请求仅在现有Chat Cookie与该设备/权益完全匹配且仍有效时进入页面；其他情况返回409，不创建nonce、Cookie、交换码、席位或Free新挂载。真实点击时，有效签名可以继续普通授权流程，失效签名返回原网站入口。

浏览器支持时只预渲染一个候选，45秒后移除；激活继续使用当前页面的会话摘要及实时授权验证，验证前隐藏私人内容并禁止业务写入。原链接、修饰键/新标签及不支持浏览器保持普通入口。公共资源总预算128、每域最多48、并发6（三域各2），按版本URL复用浏览器缓存；显式省流停用，历史网络类型估计不再误关闭预取。

回归：`tests/test_chat_preparation.py`、`tests/test_chat_entry_fastpath.py`、`tests/test_free_access.py`，及`node tests/dashboard_prepared_navigation.cjs`、`node tests/dashboard_preparation_budget.cjs`。真实原生预渲染还需在无调试器连接时检验activationStart、激活授权和可发送标记；有头后台测试，不抢焦点。

Dashboard 公共资源预取按镜像域轮转，不按权益卡数量分配带宽：同一用户同时拥有福利 Plus 和正式 Plus 时，不会让 Plus 获得双份配额而挤占 Free/Pro。每页最多128项、每域48项、同时6项（三域各2项）；显式省流模式停止。公开资源与用户权限分离，身份变化清理页面内准备状态；浏览器缓存只保留版本化公开文件。
