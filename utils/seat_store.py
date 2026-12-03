"""Persistent formal bindings, sharing the existing capacity predicate.

A seat records delivery identity, not a second financial balance. Linked paid
orders remain authoritative. All writes use the caller's SQLite transaction.
"""
from __future__ import annotations

from dataclasses import dataclass

from utils import store
from utils.plans import plan_detail


@dataclass(frozen=True)
class Seat:
    entitlement_id: str
    account_id: str
    source_order_id: str
    density: str
    generation: int
    released: bool


def migrate(conn) -> None:
    conn.execute('''CREATE TABLE IF NOT EXISTS entitlement_seats (
        entitlement_id TEXT PRIMARY KEY REFERENCES user_entitlements(entitlement_id),
        account_id TEXT NOT NULL,
        source_order_id TEXT NOT NULL,
        density TEXT NOT NULL CHECK(density IN ('shared','solo')),
        generation INTEGER NOT NULL CHECK(generation > 0),
        released INTEGER NOT NULL DEFAULT 0 CHECK(released IN (0,1))
    )''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_entitlement_seats_account '
                 'ON entitlement_seats(account_id)')


def get(conn, eid: str) -> Seat | None:
    row = conn.execute('SELECT entitlement_id,account_id,source_order_id,density,generation,released '
                       'FROM entitlement_seats WHERE entitlement_id=?', (eid,)).fetchone()
    return Seat(*row) if row else None


def sources(conn, eid, email, tier):
    # Reuse the ledger's immutable owner/plan validation; corrupt or transferred
    # orders must not become capacity claims through a second query path.
    from utils.entitlement_store import _source_orders
    return _source_orders(conn, eid, email, tier, [])[0]


def source_details(conn, order_id):
    from utils.entitlement_store import _window
    row = conn.execute('SELECT ' + store._ORDER_COLS + ' FROM orders WHERE order_id=?',
                       (order_id,)).fetchone()
    if not row:
        return None
    order = store._order_row_to_dict(row)
    window = _window(order['tier_id'], order['created_at'], order['expires_at'], conn=conn,
                     snapshot_tier=order['snapshot_tier'], duration_seconds=order['duration_seconds'],
                     service_start_at=order['service_start_at'], payment_time_source=order['payment_time_source'])
    if window is None:
        return None
    if order['snapshot_density']:
        return window, order['snapshot_density']
    detail = plan_detail(order['tier_id'], conn=conn)
    return window, detail['density'] if detail else 'shared'


def reservation_source(conn, seat: Seat, email, tier, now):
    """Resolve continuous renewal before testing retention, even after downtime.

    Legacy orders have no immutable paid_at. Their latest write timestamp is
    only an upper bound: a currently-paid order written before the old boundary
    proves payment was already known then. A later/unknown write cannot prove
    continuity and must not resurrect a reservation that may have been resold.
    The payment-event model will replace this legacy bound with verified time.
    """
    if seat.released:
        return None
    valid = sources(conn, seat.entitlement_id, email, tier)
    if not any(oid == seat.source_order_id for _, oid in valid):
        return None
    from utils.seed_lifecycle import _paid_orders, _period_days, retention_days
    paid = _paid_orders(conn, email)
    rows = {order['order_id']: order for order in paid}

    def end_of_retention(oid, window):
        return window[2] + retention_days(_period_days(rows[oid], window[1], window[2], paid, conn=conn)) * 86400

    current = seat.source_order_id
    detail = source_details(conn, current)
    if detail is None:
        return None
    window, _ = detail
    until = end_of_retention(current, window)
    for expiry, oid in sorted(valid):
        if expiry <= window[2]:
            continue
        next_detail = source_details(conn, oid)
        if next_detail is None or next_detail[1] != seat.density:
            continue
        from utils.catalog_store import order_terms
        original, next_terms = order_terms(conn, seat.source_order_id), order_terms(conn, oid)
        if original and next_terms and original['seat_count'] != next_terms['seat_count']:
            continue
        candidate = rows[oid]
        verified_at = candidate.get('verified_paid_at')
        if type(verified_at) is int and verified_at > 0:
            renewal_at = verified_at
        else:
            created, updated = candidate['created_at'], candidate['updated_at']
            # Missing or malformed legacy timing is not permission to resurrect.
            if not isinstance(created, int) or not isinstance(updated, int) or min(created, updated) <= 0:
                continue
            renewal_at = max(created, updated)
        if renewal_at >= until:
            continue
        current, window = oid, next_detail[0]
        until = end_of_retention(current, window)
    return current if now < until else None


def retained(conn, seat: Seat, email, tier, now):
    """A read-time boundary, independent of sweeper timing and account health."""
    return reservation_source(conn, seat, email, tier, now) is not None


def reconcile(conn, eid, email, tier, now) -> Seat | None:
    """Renew within an existing reservation; release before considering new supply."""
    seat = get(conn, eid)
    if seat is None or seat.released:
        return seat
    source = reservation_source(conn, seat, email, tier, now)
    if source is None:
        from utils.retention_cleanup import enqueue
        enqueue(conn, seat, now)
        conn.execute('UPDATE entitlement_seats SET released=1,generation=generation+1 '
                     'WHERE entitlement_id=?', (eid,))
    else:
        conn.execute('UPDATE entitlement_seats SET source_order_id=? WHERE entitlement_id=?',
                     (source, eid))
    return get(conn, eid)


def bind(conn, eid, account_id, source_order_id, density) -> Seat:
    conn.execute('''INSERT INTO entitlement_seats
        (entitlement_id,account_id,source_order_id,density,generation,released)
        VALUES (?,?,?,?,1,0) ON CONFLICT(entitlement_id) DO UPDATE SET
        account_id=excluded.account_id,source_order_id=excluded.source_order_id,
        density=excluded.density,generation=entitlement_seats.generation+1,released=0''',
        (eid, account_id, source_order_id, density))
    return get(conn, eid)


def occupants(conn, account_ids, excluded_seed, now):
    """Return identity/density pairs, deduplicated with legacy bindings and Holds."""
    if not account_ids:
        return {}
    placeholders = ','.join('?' for _ in account_ids)
    rows = conn.execute('''SELECT s.entitlement_id,a.email,a.seed,e.tier FROM entitlement_seats s
        JOIN user_entitlements e ON e.entitlement_id=s.entitlement_id
        JOIN user_auth a ON a.user_id=e.user_id
        WHERE s.account_id IN (''' + placeholders + ') AND s.released=0', tuple(account_ids)).fetchall()
    result = {}
    for eid, email, seed, tier in rows:
        if seed == excluded_seed:
            continue
        seat = get(conn, eid)
        if retained(conn, seat, email, tier, now):
            result[seed] = seat.density == 'solo'
    return result


def has_delivery(conn, email, tier, now):
    seat = for_user_tier(conn, email, tier)
    return bool(seat and retained(conn, seat, email, tier, now))


def service_account(conn, seat, email, tier, now):
    """Only stable account identity can recover an existing delivery."""
    if not retained(conn, seat, email, tier, now):
        return None
    row = conn.execute('SELECT token,plan_type,status FROM accounts WHERE account_id=?',
                       (seat.account_id,)).fetchone()
    if not row or row[1] != tier or row[2] != 'healthy':
        return None
    return seat.account_id


def for_user_tier(conn, email, tier) -> Seat | None:
    row = conn.execute("SELECT e.entitlement_id FROM user_entitlements e "
                       "JOIN user_auth a ON a.user_id=e.user_id WHERE a.email=? AND e.tier=?",
                       (email, tier)).fetchone()
    return get(conn, row[0]) if row else None
