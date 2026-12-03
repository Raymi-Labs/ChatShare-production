"""Approved 2026-09 trial-operation offers; explicit initial price list.

Applying is explicit, transactional and idempotent. Never run on every startup:
operators may subsequently adjust prices for new orders. The operator has
authorized removal of old offers; existing test records are left in place.
"""
import hashlib
import json
import time

PERIODS = (7, 30, 90)
RETENTION = {7: 1, 30: 3, 90: 6}
PRICES = {
    ('plus', 5): (12, 31, 87), ('plus', 3): (21, 51, 143), ('plus', 1): (62, 154, 431),
    ('pro', 5): (54, 136, 381), ('pro', 3): (91, 227, 635), ('pro', 1): (272, 680, 1904),
}


def offers():
    return [dict(plan_id=f'launch-202609-{tier}-{seats}p-{days}d', tier=tier,
                 density='solo' if seats == 1 else 'shared', seat_count=seats, days=days,
                 amount_minor=price * 100, currency='CNY', listed=1)
            for (tier, seats), prices in PRICES.items() for days, price in zip(PERIODS, prices)]


SKU_IDS = frozenset(row['plan_id'] for row in offers())
DEFAULT_PLAN = 'launch-202609-plus-5p-30d'


def snapshot(conn):
    return [list(row) for row in conn.execute('SELECT * FROM plan_catalog ORDER BY plan_id')]


def fingerprint(conn):
    return hashlib.sha256(json.dumps(snapshot(conn), ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def apply(conn, *, expected_fingerprint):
    """Caller owns an initialized DB; fail if the reviewed catalog has changed."""
    conn.execute('BEGIN IMMEDIATE')
    try:
        if fingerprint(conn) != expected_fingerprint:
            raise ValueError('Catalog changed since preview; inspect it again')
        target = offers()
        columns = tuple(target[0])
        changed = []
        for row in target:
            prior = conn.execute('SELECT '+','.join(columns)+' FROM plan_catalog WHERE plan_id=?',
                                 (row['plan_id'],)).fetchone()
            values = tuple(row[key] for key in columns)
            if prior is not None and tuple(prior) == values:
                continue
            conn.execute('''INSERT INTO plan_catalog
                (plan_id,tier,density,seat_count,days,amount_minor,currency,listed,version,updated_at)
                VALUES(?,?,?,?,?,?,?,?,1,?) ON CONFLICT(plan_id) DO UPDATE SET
                tier=excluded.tier,density=excluded.density,seat_count=excluded.seat_count,
                days=excluded.days,amount_minor=excluded.amount_minor,currency=excluded.currency,
                listed=excluded.listed,version=plan_catalog.version+1,updated_at=excluded.updated_at''',
                         (*values, int(time.time())))
            changed.append(row['plan_id'])
        placeholders = ','.join('?' for _ in SKU_IDS)
        retired = [row[0] for row in conn.execute(
            f'SELECT plan_id FROM plan_catalog WHERE plan_id NOT IN ({placeholders})', tuple(SKU_IDS))]
        conn.execute(f'DELETE FROM plan_catalog WHERE plan_id NOT IN ({placeholders})', tuple(SKU_IDS))
        conn.commit()
        return {'updated': changed, 'deleted': retired, 'listed': len(target), 'fingerprint': fingerprint(conn)}
    except BaseException:
        conn.rollback()
        raise
