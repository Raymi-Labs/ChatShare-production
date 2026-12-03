"""Persistent entitlement identities; order rows remain the financial authority."""
from __future__ import annotations

import asyncio
from contextlib import closing
import time
from typing import Literal, NamedTuple, TypedDict
import uuid

from utils import seat_store, store
from utils.entitlements import _order_window
from utils.Logger import logger


class Entitlement(TypedDict):
    entitlement_id: str
    user_id: str
    tier: str
    source_order_id: str | None
    expires_at: int | None
    account_id: str | None
    status: Literal['active', 'pending_activation', 'expired', 'revoked', 'suspended']


class Conflict(TypedDict):
    code: str


class EntitlementResult(TypedDict):
    entitlements: list[Entitlement]
    conflicts: list[Conflict]


def migrate(conn) -> None:
    """Add only identity, delivery and source links; never copy financial windows."""
    conn.execute('BEGIN IMMEDIATE')
    try:
        conn.execute('''CREATE TABLE IF NOT EXISTS user_entitlements (
            entitlement_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            tier TEXT NOT NULL CHECK(tier IN ('plus','pro')),
            account_id TEXT,
            delivery_state TEXT NOT NULL CHECK(delivery_state IN ('pending','adopted','invalidated')),
            UNIQUE(user_id,tier)
        )''')
        conn.execute('''CREATE TABLE IF NOT EXISTS entitlement_orders (
            order_id TEXT PRIMARY KEY,
            entitlement_id TEXT NOT NULL REFERENCES user_entitlements(entitlement_id),
            source_email TEXT NOT NULL,
            source_plan TEXT NOT NULL,
            invalidated INTEGER NOT NULL DEFAULT 0
        )''')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_entitlement_orders_owner '
                     'ON entitlement_orders(entitlement_id)')
        seat_store.migrate(conn)
        conn.execute('COMMIT')
    except BaseException:
        if conn.in_transaction:
            conn.execute('ROLLBACK')
        raise


def _conflict(conflicts: list[Conflict], code: str) -> None:
    value: Conflict = {'code': code}
    if value not in conflicts:
        conflicts.append(value)


def _auth(conn, email):
    return conn.execute('SELECT user_id,seed,status FROM user_auth WHERE email=?', (email,)).fetchone()


def _window(plan, created, expiry, *, conn=None, **snapshot):
    """Resolve legacy terms without leaving the caller's catalog transaction."""
    try:
        return _order_window({'tier_id': plan, 'created_at': created, 'expires_at': expiry, **snapshot}, conn=conn)
    except (TypeError, ValueError, OverflowError):
        return None


class _LegacyBinding(NamedTuple):
    account_id: str | None
    service_ready: bool


def _legacy_binding(conn, auth, tier, now, conflicts) -> _LegacyBinding:
    """Keep identity during temporary service failures, never across reassignment."""
    _, seed, auth_status = auth
    unavailable = _LegacyBinding(None, False)
    if conn.execute('SELECT COUNT(*) FROM user_auth WHERE seed=?', (seed,)).fetchone()[0] != 1:
        _conflict(conflicts, 'ambiguous_seed_owner')
        return unavailable
    user = conn.execute('SELECT plan_type,current_account,status FROM users WHERE seed=?', (seed,)).fetchone()
    if not user or not user[1]:
        return unavailable
    account = conn.execute('SELECT account_id,plan_type,status FROM accounts WHERE token=?', (user[1],)).fetchone()
    if not account:
        _conflict(conflicts, 'binding_account_missing')
        return unavailable
    if user[0] not in ('plus', 'pro') or user[0] != account[1]:
        _conflict(conflicts, 'binding_tier_mismatch')
        return unavailable
    if (auth_status != 'active' or user[2] != 'active' or user[0] != tier
            or account[2] not in ('healthy', 'unhealthy')):
        # Manual disable, dead/unknown state and user suspension retain the
        # existing explicit-reactivation requirement.
        return unavailable
    ready = account[2] == 'healthy'
    return _LegacyBinding(account[0], ready)


def _source_orders(conn, entitlement_id, email, tier, conflicts):
    rows = conn.execute('''SELECT l.order_id,l.source_email,l.source_plan,l.invalidated,
        o.email,o.tier_id,o.status,o.created_at,o.expires_at,o.snapshot_tier,
        o.duration_seconds,o.service_start_at,o.payment_time_source
        FROM entitlement_orders l LEFT JOIN orders o ON o.order_id=l.order_id
        WHERE l.entitlement_id=? ORDER BY l.order_id''', (entitlement_id,)).fetchall()
    paid = []
    invalid = []
    for (oid, owner, plan, invalidated, current_owner, current_plan, status, created, expires,
         snapshot_tier, duration_seconds, service_start_at, payment_time_source) in rows:
        if invalidated or owner != email or current_owner != email or current_plan != plan:
            _conflict(conflicts, 'order_source_changed')
            invalid.append(oid)
            continue
        window = _window(current_plan, created, expires, conn=conn, snapshot_tier=snapshot_tier,
                         duration_seconds=duration_seconds, service_start_at=service_start_at,
                         payment_time_source=payment_time_source)
        if not window or window[0] != tier:
            _conflict(conflicts, 'order_source_invalid')
            invalid.append(oid)
            continue
        if status == 'paid':
            paid.append((window[2], oid))
    return paid, invalid


def _project(conn, email, auth, now, *, sync=False) -> EntitlementResult:
    result: EntitlementResult = {'entitlements': [], 'conflicts': []}
    if auth is None:
        return result
    for eid, tier, account_id, delivery in conn.execute(
        'SELECT entitlement_id,tier,account_id,delivery_state FROM user_entitlements '
        'WHERE user_id=? ORDER BY tier', (auth[0],),
    ).fetchall():
        paid, invalid = _source_orders(conn, eid, email, tier, result['conflicts'])
        expiry, source = max(paid) if paid else (None, None)
        seat = (seat_store.reconcile(conn, eid, email, tier, now) if sync
                else seat_store.get(conn, eid))
        verified = (_legacy_binding(conn, auth, tier, now, result['conflicts'])
                    if seat is None else _LegacyBinding(None, False))
        identity_valid = (delivery == 'adopted' and account_id is not None
                          and account_id == verified.account_id)
        binding_valid = identity_valid and verified.service_ready
        if seat is not None:
            account_id = seat_store.service_account(conn, seat, email, tier, now)
            binding_valid = account_id is not None
        if not paid:
            status = 'revoked'
        elif expiry <= now:
            status = 'expired'
        elif auth[2] != 'active':
            status = 'suspended'
        else:
            status = 'active' if binding_valid else 'pending_activation'
        if sync:
            for oid in invalid:
                conn.execute('UPDATE entitlement_orders SET invalidated=1 WHERE order_id=?', (oid,))
            if seat is None and delivery == 'adopted' and (not identity_valid or not paid or expiry <= now):
                conn.execute("UPDATE user_entitlements SET delivery_state='invalidated' WHERE entitlement_id=?", (eid,))
        result['entitlements'].append({
            'entitlement_id': eid, 'user_id': auth[0], 'tier': tier,
            'source_order_id': source, 'expires_at': expiry,
            'account_id': account_id if binding_valid and status == 'active' else None, 'status': status,
        })
    return result


def sync_on_conn(conn, email: str, ts: int) -> EntitlementResult:
    """Reconcile under an existing writer transaction (including payment facts)."""
    if not conn.in_transaction:
        raise store.StoreError('Entitlement reconciliation requires a transaction')
    auth = _auth(conn, email)
    if auth is None:
        return {'entitlements': [], 'conflicts': []}
    conflicts: list[Conflict] = []
    orders = [store._order_row_to_dict(row) for row in conn.execute(
        'SELECT ' + store._ORDER_COLS + " FROM orders WHERE email=? AND status='paid' ORDER BY order_id",
        (email,),
    ).fetchall()]
    windows = {order['order_id']: _window(
        order['tier_id'], order['created_at'], order['expires_at'], conn=conn,
        snapshot_tier=order['snapshot_tier'], duration_seconds=order['duration_seconds'],
        service_start_at=order['service_start_at'], payment_time_source=order['payment_time_source'])
        for order in orders}
    live_tiers = {window[0] for window in windows.values() if window and window[2] > ts}
    for order in orders:
        oid, plan = order['order_id'], order['tier_id']
        window = windows[oid]
        if not window:
            if order['payment_time_source'] is None:
                _conflict(conflicts, 'unknown_paid_plan')
            continue
        tier = window[0]
        linked = conn.execute('''SELECT e.user_id,e.tier FROM entitlement_orders l
            JOIN user_entitlements e ON e.entitlement_id=l.entitlement_id WHERE l.order_id=?''', (oid,)).fetchone()
        if linked and linked != (auth[0], tier):
            _conflict(conflicts, 'order_source_changed')
            continue
        row = conn.execute('SELECT entitlement_id FROM user_entitlements WHERE user_id=? AND tier=?',
                           (auth[0], tier)).fetchone()
        if row:
            eid = row[0]
        else:
            eid = uuid.uuid4().hex
            candidate = _legacy_binding(conn, auth, tier, ts, conflicts)
            account_id = candidate.account_id if candidate.service_ready and tier in live_tiers else None
            conn.execute('INSERT INTO user_entitlements VALUES (?,?,?,?,?)',
                         (eid, auth[0], tier, account_id, 'adopted' if account_id else 'pending'))
        conn.execute('INSERT OR IGNORE INTO entitlement_orders '
                     '(order_id,entitlement_id,source_email,source_plan) VALUES (?,?,?,?)',
                     (oid, eid, email, plan))
    result = _project(conn, email, auth, ts, sync=True)
    for conflict in conflicts:
        _conflict(result['conflicts'], conflict['code'])
    _mark_delivered_orders(conn, result['entitlements'])
    return result


def _mark_delivered_orders(conn, entitlements):
    for item in entitlements:
        if item['status'] == 'active':
            conn.execute("UPDATE orders SET activation_status='active' WHERE status='paid' "
                         "AND activation_status='pending' AND order_id IN "
                         "(SELECT order_id FROM entitlement_orders WHERE entitlement_id=? AND invalidated=0)",
                         (item['entitlement_id'],))


def sync_user_entitlements(email: str, now: int | None = None) -> EntitlementResult:
    """Atomically reconcile paid source links and one-time legacy seat adoption."""
    ts = int(time.time()) if now is None else int(now)
    from utils import catalog_store
    catalog_store.get('plus-shared-1m')
    with store._WRITE_LOCK, closing(store._connect()) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            result = sync_on_conn(conn, email, ts)
            conn.commit()
            return result
        except BaseException:
            conn.rollback()
            raise


def list_user_entitlements(email: str, now: int | None = None) -> EntitlementResult:
    """Read a consistent projection; never initialize schema or discover new orders."""
    ts = int(time.time()) if now is None else int(now)
    from utils import catalog_store
    catalog_store.get('plus-shared-1m')
    with closing(store._connect()) as conn:
        conn.execute('BEGIN')
        try:
            return _project(conn, email, _auth(conn, email), ts)
        finally:
            conn.execute('ROLLBACK')


def _pending_deliveries(now):
    """Select first deliveries with receipt-backed, still-valid paid windows."""
    with closing(store._connect()) as conn:
        return conn.execute('''SELECT DISTINCT a.email,e.entitlement_id
            FROM user_entitlements e
            JOIN user_auth a ON a.user_id=e.user_id
            JOIN entitlement_orders l ON l.entitlement_id=e.entitlement_id
            JOIN orders o ON o.order_id=l.order_id
            JOIN payment_receipts r ON r.order_id=o.order_id
            WHERE a.status='active' AND e.delivery_state='pending' AND e.account_id IS NULL
              AND NOT EXISTS (SELECT 1 FROM entitlement_seats s WHERE s.entitlement_id=e.entitlement_id)
              AND l.invalidated=0 AND l.source_email=a.email AND o.email=a.email
              AND l.source_plan=o.tier_id AND o.snapshot_tier=e.tier
              AND o.status='paid' AND o.activation_status='pending' AND o.expires_at>?
              AND o.verified_paid_at>0 AND r.paid_at=o.verified_paid_at
              AND r.payment_status='verified'
            ORDER BY a.email,e.entitlement_id''', (now,)).fetchall()


async def activate_pending_entitlements(now=None):
    """Retry first delivery only; financial windows and existing seats stay intact.

    Each activation uses the established serialized allocation transaction.
    Running scans concurrently or restarting cannot add a second formal Seat.
    SQLite work runs off the event loop; failure of one owner does not abort others.
    """
    ts = int(time.time()) if now is None else int(now)
    outcomes = {'checked': 0, 'active': 0, 'deferred': 0, 'failed': 0}
    for email, entitlement_id in await asyncio.to_thread(_pending_deliveries, ts):
        outcomes['checked'] += 1
        try:
            result = await asyncio.to_thread(activate_entitlement, email, entitlement_id, ts)
            key = 'active' if result and result['status'] == 'active' else 'deferred'
            outcomes[key] += 1
        except Exception as exc:
            outcomes['failed'] += 1
            # Neither customer identity nor arbitrary exception text belongs in logs.
            logger.warning(f'[pending_delivery] activation failed: {type(exc).__name__}')
    return outcomes


def activate_entitlement(email: str, entitlement_id: str, now: int | None = None) -> Entitlement | None:
    """Explicitly deliver a paid tier, atomically with the shared capacity check.

    This operation never discovers new orders or modifies the user's legacy
    seed binding. Already delivered but unhealthy seats await recovery/manual
    switching; only released seats can automatically pick a different account.
    """
    from utils import seed_lifecycle
    import json

    ts = int(time.time()) if now is None else int(now)
    seed_lifecycle._fleet_health()  # Resolve eager runtime imports before locking.
    from utils import catalog_store
    catalog_store.get('plus-shared-1m')
    with store._WRITE_LOCK, closing(store._connect()) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            auth = _auth(conn, email)
            owner = conn.execute('SELECT user_id,tier FROM user_entitlements WHERE entitlement_id=?',
                                 (entitlement_id,)).fetchone()
            if auth is None or owner is None or owner[0] != auth[0]:
                conn.commit()
                return None
            tier = owner[1]
            items = _project(conn, email, auth, ts, sync=True)['entitlements']
            item = next(item for item in items if item['entitlement_id'] == entitlement_id)
            seat = seat_store.get(conn, entitlement_id)
            unique_owner = conn.execute('SELECT COUNT(*) FROM user_auth WHERE seed=?', (auth[1],)).fetchone()[0] == 1
            if (item['status'] in ('active', 'pending_activation') and unique_owner
                    and (seat is None or seat.released)):
                detail = seat_store.source_details(conn, item['source_order_id'])
                density = detail[1]
                from utils import catalog_store
                terms = catalog_store.order_terms(conn, item['source_order_id'])
                capacity = terms['seat_count'] if terms else 0
                legacy = conn.execute('SELECT account_id FROM user_entitlements WHERE entitlement_id=?',
                                      (entitlement_id,)).fetchone()[0]
                hold = conn.execute('SELECT value FROM meta WHERE key=?',
                                    (seed_lifecycle._RESERVATION_PREFIX + item['source_order_id'],)).fetchone()
                reserved = json.loads(hold[0])['account'] if hold else None
                candidates = seed_lifecycle.allocation_candidates(
                    conn, tier, density, capacity, auth[1], ts, preferred=(reserved,) if reserved else ())
                if seat is None and legacy:
                    candidates = [row for row in candidates if row[1] == legacy]
                if capacity > 0:
                    for token, account_id in candidates:
                        if seed_lifecycle._candidate_denial(conn, token, tier, auth[1], capacity, density, ts, vehicle_size=capacity) is None:
                            catalog_store.bind_vehicle(conn, token, capacity)
                            seat_store.bind(conn, entitlement_id, account_id, item['source_order_id'], density)
                            break
            result = next(item for item in _project(conn, email, auth, ts)['entitlements']
                          if item['entitlement_id'] == entitlement_id)
            _mark_delivered_orders(conn, [result])
            conn.commit()
            return result
        except BaseException:
            conn.rollback()
            raise
