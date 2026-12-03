"""SQLite-owned offer versions; IDs are opaque and historical orders are snapshots."""
from contextlib import closing
import time

from utils import configs, store

DAYS = (1, 7, 30, 90, 365)
COLUMNS = 'plan_id,tier,density,seat_count,days,amount_minor,currency,listed,version'


def ensure(conn):
    if conn.execute("SELECT 1 FROM meta WHERE key='catalog.initialized.v1'").fetchone():
        return
    conn.execute('''CREATE TABLE IF NOT EXISTS plan_catalog (
        plan_id TEXT PRIMARY KEY,tier TEXT NOT NULL,density TEXT NOT NULL,
        seat_count INTEGER NOT NULL,days INTEGER NOT NULL,amount_minor INTEGER NOT NULL,
        currency TEXT NOT NULL,listed INTEGER NOT NULL,version INTEGER NOT NULL,updated_at INTEGER NOT NULL
    )''')
    conn.execute('CREATE TABLE IF NOT EXISTS vehicle_sizes(account_id TEXT PRIMARY KEY,seat_count INTEGER NOT NULL)')
    from utils.plans import PRICE_TABLE, DURATION_DAYS
    seats = int(getattr(configs, 'max_shared_seeds_per_account', 0) or 0)
    for tier, densities in PRICE_TABLE.items():
        for density, terms in densities.items():
            for duration, price in terms.items():
                conn.execute('INSERT OR IGNORE INTO plan_catalog VALUES(?,?,?,?,?,?,?,?,1,?)',
                             (f'{tier}-{density}-{duration}', tier, density, 1 if density == 'solo' else seats,
                              DURATION_DAYS[duration], price * 100, 'CNY', 1, int(time.time())))
    # The original catalog had only legacy IDs. Freeze their unsnapshotted N
    # before the first edit; preserve all financial and validity fields.
    conn.execute('''UPDATE orders SET snapshot_seat_count=(SELECT seat_count FROM plan_catalog WHERE plan_id=orders.tier_id),
                    snapshot_tier=COALESCE(snapshot_tier,(SELECT tier FROM plan_catalog WHERE plan_id=orders.tier_id)),
                    snapshot_density=COALESCE(snapshot_density,(SELECT density FROM plan_catalog WHERE plan_id=orders.tier_id)),
                    duration_seconds=COALESCE(duration_seconds,(SELECT days*86400 FROM plan_catalog WHERE plan_id=orders.tier_id)),
                    catalog_version=COALESCE(catalog_version,1)
                    WHERE snapshot_seat_count IS NULL AND tier_id IN (SELECT plan_id FROM plan_catalog)''')
    conn.execute("INSERT INTO meta(key,value) VALUES('catalog.legacy_shared_n.v1',?)", (str(seats),))
    conn.execute("INSERT INTO meta(key,value) VALUES('catalog.initialized.v1','1')")


def _read(row):
    if row is None:
        return None
    result = dict(zip(COLUMNS.split(','), row))
    result['id'] = result.pop('plan_id')
    result['listed'] = bool(result['listed'])
    return result


def get(plan_id, *, conn=None):
    if conn is not None:
        ensure(conn)
        return _read(conn.execute('SELECT ' + COLUMNS + ' FROM plan_catalog WHERE plan_id=?', (plan_id,)).fetchone())
    with closing(store._connect()) as connection:
        # Initialization has to be atomic, but ordinary reads do not acquire a writer lock.
        exists = connection.execute("SELECT 1 FROM meta WHERE key='catalog.initialized.v1'").fetchone()
        if not exists:
            connection.execute('BEGIN IMMEDIATE')
            try:
                ensure(connection)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        return _read(connection.execute('SELECT ' + COLUMNS + ' FROM plan_catalog WHERE plan_id=?', (plan_id,)).fetchone())


def all_rows():
    get('plus-shared-1m')
    with closing(store._connect()) as conn:
        return [_read(row) for row in conn.execute('SELECT ' + COLUMNS + ' FROM plan_catalog ORDER BY tier,density,seat_count,days,plan_id')]


def save(plan_id, *, tier, density, seat_count, duration_days, amount_minor, currency='CNY', listed=True):
    if (not isinstance(plan_id, str) or not plan_id.strip() or len(plan_id) > 160
            or any(ord(c) < 32 for c in plan_id) or tier not in ('plus', 'pro')
            or density not in ('solo', 'shared') or type(seat_count) is not int
            or not 1 <= seat_count <= 2**31-1
            or (density == 'solo' and seat_count != 1) or (density == 'shared' and seat_count < 2)
            or type(duration_days) is not int or duration_days not in DAYS
            or type(amount_minor) is not int or not 0 < amount_minor <= 2**63-1
            or type(listed) is not bool or currency != 'CNY'):
        raise ValueError('Invalid catalog terms')
    with store._WRITE_LOCK, closing(store._connect()) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            ensure(conn)
            for days, amount in conn.execute('SELECT days,amount_minor FROM plan_catalog '
                    'WHERE tier=? AND density=? AND seat_count=? AND currency=? AND listed=1 AND plan_id!=?',
                    (tier, density, seat_count, currency, plan_id)):
                if listed and ((days < duration_days and amount * duration_days <= amount_minor * days)
                               or (days > duration_days and amount * duration_days >= amount_minor * days)):
                    raise ValueError('Longer durations must have a lower daily rate')
            conn.execute('''INSERT INTO plan_catalog VALUES(?,?,?,?,?,?,?,?,1,?) ON CONFLICT(plan_id) DO UPDATE SET
                tier=excluded.tier,density=excluded.density,seat_count=excluded.seat_count,
                days=excluded.days,amount_minor=excluded.amount_minor,currency=excluded.currency,
                listed=excluded.listed,version=plan_catalog.version+1,updated_at=excluded.updated_at''',
                         (plan_id,tier,density,seat_count,duration_days,amount_minor,currency,int(listed),int(time.time())))
            result = _read(conn.execute('SELECT ' + COLUMNS + ' FROM plan_catalog WHERE plan_id=?', (plan_id,)).fetchone())
            conn.commit()
            return result
        except BaseException:
            conn.rollback()
            raise


def order_terms(conn, order_id):
    """Frozen terms win over a mutable offer, including after unlisting."""
    ensure(conn)
    row = conn.execute('SELECT tier_id,snapshot_tier,snapshot_density,snapshot_seat_count,duration_seconds,catalog_version '
                       'FROM orders WHERE order_id=?', (order_id,)).fetchone()
    if row is None:
        return None
    current = get(row[0], conn=conn)
    if row[1] and row[2] and row[4]:
        return {'id': row[0], 'tier': row[1], 'density': row[2],
                'seat_count': row[3] if row[3] is not None else (current or {}).get('seat_count', 0),
                'days': row[4] // 86400, 'version': row[5]}
    return current


def vehicle_size(conn, account, now):
    """An occupied vehicle retains its first Hold's promise; an empty one resets."""
    from utils import seed_lifecycle
    tokens = store.sibling_account_tokens(conn, account)
    placeholders = ','.join('?' for _ in tokens)
    rows = conn.execute('SELECT account_id FROM accounts WHERE token IN (' + placeholders + ')', tokens).fetchall()
    ids = [row[0] for row in rows]
    if not ids:
        return None
    ensure(conn)
    count, solo = seed_lifecycle._account_occupancy(conn, account, '', now)
    if not count:
        return None
    sizes = [row[0] for row in conn.execute('SELECT seat_count FROM vehicle_sizes WHERE account_id IN ('
                                          + ','.join('?' for _ in ids) + ')', ids)]
    if sizes:
        return sizes[0] if len(set(sizes)) == 1 else -1
    # Legacy occupied vehicles adopt the frozen catalog capacity, not a later
    # process configuration change. Unknown retained occupants stay conservative.
    if solo:
        return 1
    row = conn.execute("SELECT value FROM meta WHERE key='catalog.legacy_shared_n.v1'").fetchone()
    return int(row[0]) if row else 0


def bind_vehicle(conn, account, seat_count):
    ensure(conn)
    for token in store.sibling_account_tokens(conn, account):
        row = conn.execute('SELECT account_id FROM accounts WHERE token=?', (token,)).fetchone()
        if row:
            conn.execute('INSERT INTO vehicle_sizes VALUES(?,?) ON CONFLICT(account_id) DO UPDATE SET seat_count=excluded.seat_count',
                         (row[0], seat_count))
