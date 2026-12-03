"""T0 snapshot arithmetic; no production command or automatic recovery policy.

The frozen ledger is authoritative for remaining time during the public period.
Orders, commercial bindings, and original entitlement rows are never rewritten.
The cutover executor must stop commercial admission and settlement first; merely
calling this module is not a completed operational freeze.
"""
import hashlib
import json


def _rows(conn, t0):
    return [dict(r) for r in conn.execute("SELECT entitlement_id,ends_at,state,source_order_id "
        "FROM entitlements WHERE state='active' AND ends_at>? ORDER BY entitlement_id", (t0,))]


def preview_on(conn, t0: int) -> dict:
    rows = _rows(conn, t0)
    return {'t0': t0, 'count': len(rows),
            'remaining_seconds': sum(r['ends_at'] - t0 for r in rows),
            'digest': hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(',', ':')).encode()).hexdigest()}


def freeze_on(conn, batch_id: str, t0: int) -> dict:
    if not batch_id or len(batch_id) > 80 or not isinstance(t0, int) or t0 < 1:
        raise ValueError('Invalid freeze identity or T0')
    old = conn.execute('SELECT * FROM pb_freeze_batches WHERE batch_id=?', (batch_id,)).fetchone()
    if old:
        if old['t0'] != t0:
            raise ValueError('Batch T0 is immutable')
        return {key: old[key] for key in ('t0','count','remaining_seconds','digest')}
    if conn.execute('SELECT 1 FROM pb_freeze_batches').fetchone():
        raise ValueError('Existing freeze requires an explicitly approved recovery policy')
    summary = preview_on(conn, t0)
    conn.execute('INSERT INTO pb_freeze_batches VALUES (?,?,?,?,?)',
                 (batch_id, t0, summary['count'], summary['remaining_seconds'], summary['digest']))
    conn.executemany('INSERT INTO pb_frozen_entitlements VALUES (?,?,?,?,?,?)',
        [(r['entitlement_id'], batch_id, r['ends_at'], r['state'], r['ends_at']-t0, r['source_order_id'])
         for r in _rows(conn, t0)])
    return summary


def restore_on(conn, batch_id: str, resumed_at: int) -> dict:
    """Rehearsal primitive. Caller must use a frozen isolated snapshot.

    Production resumption remains a separate human decision. Never overwrite
    changed entitlements or restore a database over new public-period content.
    """
    batch = conn.execute('SELECT * FROM pb_freeze_batches WHERE batch_id=?', (batch_id,)).fetchone()
    if batch is None or type(resumed_at) is not int or resumed_at < batch['t0']:
        raise ValueError('Invalid frozen batch or resumption time')
    old = conn.execute('SELECT resumed_at FROM pb_restore_batches WHERE batch_id=?', (batch_id,)).fetchone()
    if old and old['resumed_at'] != resumed_at:
        raise ValueError('Resumption time is immutable')
    rows = conn.execute('SELECT f.*,e.ends_at,e.state,e.source_order_id AS current_order '
        'FROM pb_frozen_entitlements f JOIN entitlements e USING(entitlement_id) WHERE f.batch_id=?',
        (batch_id,)).fetchall()
    if len(rows) != batch['count'] or sum(r['remaining_seconds'] for r in rows) != batch['remaining_seconds']:
        raise ValueError('Frozen entitlement manifest changed')
    original = [dict(entitlement_id=r['entitlement_id'], ends_at=r['original_ends_at'],
                     state=r['original_state'], source_order_id=r['source_order_id'])
                for r in sorted(rows, key=lambda r: r['entitlement_id'])]
    digest = hashlib.sha256(json.dumps(original, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if digest != batch['digest'] or any(r['remaining_seconds'] != r['original_ends_at']-batch['t0'] for r in rows):
        raise ValueError('Frozen entitlement manifest digest changed')
    for row in rows:
        expected = resumed_at + row['remaining_seconds'] if old else row['original_ends_at']
        if (row['ends_at'] != expected or row['state'] != row['original_state']
                or row['current_order'] != row['source_order_id']):
            raise ValueError('Entitlement changed since snapshot; refusing overwrite')
    if not old:
        conn.executemany('UPDATE entitlements SET ends_at=? WHERE entitlement_id=?',
            [(resumed_at+r['remaining_seconds'], r['entitlement_id']) for r in rows])
        conn.execute('INSERT INTO pb_restore_batches VALUES (?,?)', (batch_id, resumed_at))
    return dict(t0=batch['t0'], resumed_at=resumed_at, count=batch['count'],
                remaining_seconds=batch['remaining_seconds'], digest=batch['digest'])
