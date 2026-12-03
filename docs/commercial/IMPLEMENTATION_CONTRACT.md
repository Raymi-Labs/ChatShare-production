# Commercial MVP implementation seams

Status: frozen initial worker boundary / 2026-10-26. Product promises remain TEST_CONTRACT.md and PRD.md. This document names Python and HTTP surfaces so independent workers can integrate. It is not evidence of existing implementation.

## Ownership and package

- `site/chatshare_site/`: new FastAPI/Jinja2 business package. Add `site/` to PYTHONPATH; never `import site` (stdlib collision).
- Backend worker: Python, dependencies, migrations, own unit tests. Frontend worker: `site/chatshare_site/templates/`, `site/chatshare_site/static/` only. Mirror worker: mirror control commerce implementation/migration/API and own tests.
- `tests/commercial_acceptance/` is protected, owned only by independent test agent. No implementation worker edits or skips these tests.
- Dependency owner is site-backend. Server-rendered route handlers render named templates; do not convert prototype JS into a production application.

## Catalog

`chatshare_site.catalog.list_products() -> list[dict]`. Each has `product_id`, `tier` (`plus`/`pro`), `pool_policy` (`shared_5`/`shared_3`/`exclusive`), `seat_limit`, `duration_seconds`, `retention_seconds`, `price_cents`, `title`, `enabled`. ID recommended `{tier}-{pool_policy}-{day|week|month}`. 18 products and exact amounts from PRICING. Frontend displays cents/100, never decides authoritative amount.

## Mirror transaction API

New `mirror_control.commerce` uses existing Db transactions/migrations. All functions suffixed `_on` accept SQLite connection first; caller owns BEGIN IMMEDIATE. These functions do not access network.

- `set_policy_on(c, account_id, pool_policy, at)`: administrative policy assignment. Reject occupied accounts if changing policy could violate existing commitments; assignment is metadata, not a new credential path.
- `reserve_on(c, *, client_id, subject_ref, tier, pool_policy, duration_seconds, request_key, at)` -> reservation dict. Lock exactly one eligible account seat for 900 seconds. Dict: reservation_id, account_id (internal only), tier, pool_policy, duration_seconds, reserved_until, state. Same key+payload returns same record even when at differs; altered payload raises ValueError('idempotency_conflict'). Same client/subject/tier repeated live pending reservation with another key returns existing same-product hold; different active intent conflicts. Cannot keep extending hold by retries.
- `activate_on(c, *, client_id, reservation_id, request_key, at)` -> grant dict. Client-scoped; wrong client Denied. Existing activation returns same grant/time, even with retry after deadline. New activation starts at actual at, duration is stored reservation duration. If original hold expired, recheck capacity atomically; no silent change of tier/pool. If occupied by another user raise SoldOut and no grant insertion.
- `renew_on(c, *, client_id, grant_id, duration_seconds, expected_expires_at, request_key, at)` -> grant dict. Same key returns same outcome; stale expectation/conflicting intent errors. Preserve account and pool; new expiry=max(old,at)+duration. Respect capacity if old seat has released; revoked grant cannot renew.
- `get_reservation_on(c, client_id, reservation_id, at)` -> client-scoped reservation.
- `cancel_on(c, client_id, reservation_id, at)` -> idempotent cancelled reservation; never revoke an already activated grant.
- `capacity_on(c, client_id, tier, pool_policy, at)` -> {available_seats, total_seats}. Uses local inventory only.
- Grant dict includes `grant_id`, `account_id` (internal only), `tier`, `pool_policy`, `expires_at`, `retain_until`, `released_at` (nullable). External response must use safe alias or omit raw account ID.
- Retention derived from duration exactly 86400->0; 604800->86400; 2592000->259200. At expiry access denies immediately even during retained inventory. Active+reserved+retained counts toward limit5/3/1, pools never mix.
- Existing `access.ticket_on` must work with commerce-created grants and enforce hard expiry. Legacy `/v1/grants` cannot bypass commerce inventory or change pool inadvertently.

### Mirror HTTP additions

Client auth unchanged (`x-mirror-client` + bearer).
- POST `/v1/reservations` body subject_ref,tier,pool_policy,duration_seconds,request_key
- GET/DELETE `/v1/reservations/{reservation_id}`
- POST `/v1/reservations/{reservation_id}/activate` body request_key
- POST `/v1/grants/{grant_id}/renew` body duration_seconds,expected_expires_at,request_key
- GET `/v1/capacity?tier=plus&pool_policy=shared_5`: additive policy response; preserve old response when query absent.
- Grant entry continues existing `/v1/grants/{id}/entry` with one-use ticket; browser direct to mirror.
- 401 authentication, 403 unauthorized object, 409 conflict/capacity. Public errors stable but no secret/internal raw account data.

## Business app seams

`chatshare_site.web.create_app(settings=None, *, mirror=None, mailer=None, clock=None) -> FastAPI`.
Settings accepts dictionary or typed model with `database_path`, `base_url`, `session_secret`, `epay_url`, `epay_pid`, `epay_key`, `mirror_url`, `mirror_client_id`, `mirror_secret`, `smtp_*`, `secure_cookies` (default true), `testing` (default false). Production must reject missing secrets. Tests pass explicit synthetic secrets and injected collaborators. No test bypass route may be enabled in production.

Injected `clock` callable -> integer UTC epoch. Injected `mailer.send_code(email, code, purpose)` async: raw code only passed to delivery, never logged or stored plaintext. Production SMTP adapter is real; acceptance fake holds only synthetic test code in memory.

Injected mirror adapter async methods:
- `capacity(tier,pool_policy)`
- `reserve(subject_ref,tier,pool_policy,duration_seconds,request_key)`
- `activate(reservation_id,request_key)`
- `renew(grant_id,duration_seconds,expected_expires_at,request_key)`
- `get_grant(grant_id)`
- `entry(grant_id)` -> {entry_url}
- `cancel(reservation_id)`
Mirror time is authoritative. Durable pending reconciliation keeps request keys stable and retries only business operations, never user generation. Frontend never gets mirror client secret.

### Customer HTTP contract

JSON API is canonical action surface; page POST form routes may wrap identical service functions. CSRF token required for cookie-auth mutating requests except signed payment callbacks; returned in session response and HTML meta tag. User writes always filter current customer, not body user_id.

- GET `/api/session` -> {user: null|{id,email}, csrf_token}; sets anonymous session when needed.
- POST `/api/auth/code` {email,purpose:register|login|reset}; generic response, throttled.
  Auth pages keep purpose-specific eligibility guidance and persistent inline request status next to the code field. Accepted requests must not claim confirmed delivery or reveal whether a specific email exists. `/login#code` opens code login directly; see `site/chatshare_site/templates/components/code_feedback.html` and `site/tests/test_auth_feedback.py`.
- POST `/api/auth/register` {email,password,code}; validated email unique case-insensitively; establishes same business session. At least8 chars, confirmed client validation not sufficient.
- POST `/api/auth/login` {email,password} OR {email,code}; both resolve same verified user ID.
- POST `/api/auth/reset` {email,code,password}; generic invalid challenge error, one use, revoke relevant stale sessions.
- POST `/api/auth/logout` clears session.
- GET `/api/products` -> {products:[catalog entries]}.
- POST `/api/orders` {product_id,request_key,renew_grant_id?:string} -> {order:...}; only verified logged-in users; server snapshot amounts; obtains mirror reservation for new grant, not renewal of same binding.
- GET `/api/orders` -> {orders:[own rows]}; GET `/api/orders/{id}` -> {order}; unauthorized/missing object uniform404.
- POST `/api/orders/{id}/cancel`.
- GET `/api/entitlements` -> {entitlements:[...]}; GET `/api/entitlements/{id}/entry` -> {entry_url}, no cached stale ticket reuse.
- POST/GET `/payments/epay/notify` accepts provider callback; validates canonical MD5 signature, pid, merchant order, exact two-decimal cents, successful status. Returns provider `success` only after durable payment acknowledgement; activation outage can remain pending, recover through reconciliation. Invalid signature/amount must never activate. Duplicate callbacks do not mint second entitlement.
- GET `/payments/epay/return`: display current server order state, never mark payment from query parameters.
- `app.state.service.reconcile_pending()` async -> batch reconciliation result; callable by scheduled worker and tests, bounded/fair, persisted state survives app restart. Not a public unauthenticated route.

Order view fields: id, product_id, tier,pool_policy,duration_seconds,price_cents,status (`pending_payment|paid_pending|active|cancelled|refund_pending`), reservation_id (do not need to expose publicly), created_at, paid_at, activated_at, expires_at (null until mirror confirms), grant_id (nullable), error_code (safe), payment_url (safe). Entitlement: id, tier,pool_policy,grant_id,expires_at,retain_until,status,account_alias. No upstream credentials.

## Production template contract

Layouts `base.html`, auth `login.html/register.html/recover.html`, customer `plans.html/checkout.html/pay.html/dashboard.html/renew.html/orders.html/order.html/profile.html/help.html/status.html`, admin `admin/index.html,orders.html,order.html,customers.html,products.html,grants.html,migration.html`. Backend renders real routes matching prototype URLs; avoid a second hash SPA. Mirror pages remain original mirror, not newly invented fake chat templates.

Every template context: request, csrf_token, user (null or dict), page_title, active_nav, messages (list of {level,text}), community {number:'1126584370',qr_url:'/static/community-qq.png'}, products (when relevant), order (nullable), orders/entitlements (lists), errors (dict), form (safe field values only; never password/code), selected {tier,pool_policy,duration_seconds}. Admin contexts must not leak secrets. Backend template adapter may additionally expose convenience fields.

Static assets names chosen by frontend worker; JS consumes same-origin JSON with CSRF. All pages should render meaningful HTML with empty lists and show correct actual state (never fake sample balances). User group visible unauthenticated on /plans and /help plus authenticated dashboard. QR copied exactly from approved prototype asset.

## First RED evidence scope

Initial independent tests cover exact 18 products,5/3/1 pool binding limits,20-way exclusive contention, repeat reservation/activation, request body conflict, one-subject hold ceiling, retention distinct from access, late payment capacity refusal, idempotent renewal and cross-client denial. Site auth/payment tests will follow using above HTTP seam. Passing this initial suite alone is not full TC01–08 acceptance.

## Mirror runtime permission propagation

`pool_policy` must flow from reservation to grant, entry/lease resolution and worker policy. It is not inventory-only metadata. Shared/exclusive permissions must be enforced server-side by mirror, not merely hidden in site templates: all policies deny Work/Codex/account takeover; shared denies account-wide Memory/personalization/public sharing/connectors/voice; exclusive permits Webchat features only where upstream tier supports them, never credential export/account takeover. Preserve current mature routes and authorization checks, add explicit policy rather than guessing from plan_type. Existing standalone mirror admin and 7 mirror experience pages are reused, not reimplemented in site.
