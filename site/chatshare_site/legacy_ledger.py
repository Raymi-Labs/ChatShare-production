"""Offline, atomic legacy ledger import; never collects payment or issues grants.

Only customers with a positive paid order are selected. Original ledger rows are
archived separately from live entitlements. The caller supplies already verified
mirror grants; Pro gifts and Free trials remain audit history only.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from .db import Database
from .security import email as normalize_email


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def snapshot(path):
    c = sqlite3.connect(Path(path).resolve(strict=True).as_uri() + '?mode=ro', uri=True)
    c.row_factory = sqlite3.Row
    try:
        c.execute('BEGIN')
        users = [dict(r) for r in c.execute('SELECT * FROM users WHERE user_id IN (SELECT user_id FROM orders WHERE paid_at>0 AND amount_minor>0) ORDER BY user_id')]
        data = {'users': users, 'orders': [], 'entitlements': [], 'seat_bindings': []}
        for u in users:
            data['orders'] += [dict(r) for r in c.execute('SELECT * FROM orders WHERE user_id=? ORDER BY order_id', (u['user_id'],))]
            data['entitlements'] += [dict(r) for r in c.execute('SELECT * FROM entitlements WHERE user_id=? ORDER BY entitlement_id', (u['user_id'],))]
            data['seat_bindings'] += [dict(r) for r in c.execute('SELECT b.* FROM seat_bindings b JOIN entitlements e USING(entitlement_id) WHERE e.user_id=? ORDER BY b.id', (u['user_id'],))]
        return data
    finally:
        c.close()


async def import_ledger(db, mirror, source_path, grants, *, at, actor, apply=False):
    """grants maps source entitlement IDs to reviewed Mirror API grant responses.

    No callback or allocation is performed. Source changes after a successful
    import are rejected, while a byte-equivalent rerun performs no writes.
    """
    if Path(source_path).resolve() == Path(db.path).resolve():
        raise ValueError('source and target must differ')
    if not actor.strip():
        raise ValueError('operator required')
    data = snapshot(source_path)
    if not data['users']:
        raise ValueError('no paying customers')
    active = {e['entitlement_id']: e for e in data['entitlements']
              if e['tier'] == 'plus' and e['state'] == 'active' and e['ends_at'] > at}
    if set(grants) != set(active):
        raise ValueError('exact active Plus grant coverage required')
    verified = {}
    for eid, e in active.items():
        bindings = [b for b in data['seat_bindings'] if b['entitlement_id'] == eid and b['state'] in ('active', 'retained')]
        if len(bindings) != 1:
            raise ValueError('ambiguous original account')
        expected = grants[eid]
        if expected['source_account_id'] != bindings[0]['account_id'] or expected['user_id'] != e['user_id']:
            raise ValueError('original identity or account mismatch')
        if expected.get('handoff_verified') is not True:
            raise ValueError('account handoff not verified')
        g = await mirror.get_grant(expected['grant_id'])
        if (g['account_alias'] != expected['account_alias'] or g['tier'] != e['tier']
                or g['pool_policy'] != {1: 'exclusive', 3: 'shared_3', 5: 'shared_5'}.get(e['seats'])
                or g['expires_at'] < e['ends_at'] or g['retain_until'] < e['retained_until']
                or g['released_at'] is not None):
            raise ValueError('mirror promise mismatch')
        verified[eid] = g
    if len({g['grant_id'] for g in verified.values()}) != len(verified):
        raise ValueError('duplicate grant')
    batch_hash = digest({'source': data, 'mapping': grants})
    positive = [o for o in data['orders'] if o['paid_at'] > 0 and o['amount_minor'] > 0]
    report = dict(users=len(data['users']), orders=len(data['orders']), paid_orders=len(positive),
                  paid_cents=sum(o['amount_minor'] for o in positive), active_plus=len(active),
                  pro_grants_created=0, applied=apply, new_users=0)
    with db.transaction() as c:
        c.execute('CREATE TABLE IF NOT EXISTS legacy_ledger_batches(source TEXT PRIMARY KEY,digest TEXT NOT NULL,imported_at INTEGER NOT NULL)')
        c.execute('CREATE TABLE IF NOT EXISTS legacy_ledger_rows(kind TEXT NOT NULL,source_id TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(kind,source_id))')
        old = c.execute("SELECT digest FROM legacy_ledger_batches WHERE source='carpool' ").fetchone()
        if old:
            if old[0] != batch_hash:
                raise ValueError('legacy source or mapping changed')
            if not apply:
                c.rollback()
            return report
        for u in data['users']:
            uid, mail = u['user_id'], normalize_email(u['email'])
            if (u['status'] != 'active' or u['deleted_at'] or not u['verified_at']
                    or not u['password_hash'].startswith(('pbkdf2_sha256$', 'scrypt$'))):
                raise ValueError('identity requires manual reconciliation')
            if c.execute('SELECT 1 FROM users WHERE id=? OR email=?', (uid, mail)).fetchone():
                raise ValueError('target identity collision')
            c.execute('INSERT INTO users(id,email,password_hash,verified_at,created_at) VALUES (?,?,?,?,?)',
                      (uid, mail, u['password_hash'], u['verified_at'], u['created_at']))
            report['new_users'] += 1
        for o in data['orders']:
            policy = {1: 'exclusive', 3: 'shared_3', 5: 'shared_5'}.get(o['seats'], 'legacy')
            state = 'legacy_paid' if o['paid_at'] > 0 else 'cancelled'
            c.execute('''INSERT INTO orders(id,user_id,request_key,request_body,product_id,tier,pool_policy,
                duration_seconds,retention_seconds,price_cents,title,status,created_at,paid_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (o['order_id'], o['user_id'], 'legacy:'+o['order_id'], digest(o), 'legacy:'+o['offer_id'],
                 o['tier'], policy, o['days']*86400, 0, o['amount_minor'], '历史订单', state, o['created_at'], o['paid_at'] or None))
            if o['paid_at'] > 0 and o['provider_txn']:
                c.execute('INSERT INTO payment_events VALUES (?,?,?,?)',
                          (o['provider_txn'], o['order_id'], o['amount_minor'], o['paid_at']))
            if o['refunded_minor']:
                c.execute('INSERT INTO manual_adjustments VALUES (?,?,?,?,?,?)',
                          ('legacy-refund:'+o['order_id'], o['order_id'], 'refund', o['refunded_minor'], '历史退款', o['refunded_at']))
        for eid, g in verified.items():
            e = active[eid]
            c.execute('INSERT INTO entitlements VALUES (?,?,?,?,?,?,?,?,?,?)',
                      (eid, e['user_id'], g['grant_id'], e['tier'], g['pool_policy'], g['expires_at'],
                       g['retain_until'], g['account_alias'], 'active', at))
            c.execute('INSERT INTO migration_rows VALUES (?,?,?,?,?,?,?)',
                      ('legacy:'+eid, e['user_id'], e['source_order_id'], g['account_alias'],
                       f"{e['tier']} / {e['seats']} seats", 'verified', at))
        # Archive original order/entitlement/binding facts, including cancelled
        # gifts; never archive credentials or old browser sessions.
        keys = {'orders': 'order_id', 'entitlements': 'entitlement_id', 'seat_bindings': 'id'}
        for kind, key in keys.items():
            for r in data[kind]:
                c.execute('INSERT INTO legacy_ledger_rows VALUES (?,?,?)',
                          (kind, str(r[key]), json.dumps(r, sort_keys=True)))
        c.execute('INSERT INTO legacy_ledger_batches VALUES (?,?,?)', ('carpool', batch_hash, at))
        Database.audit(c, actor, 'migration.legacy_ledger', 'carpool', 'Original ledger preserved; gifted Pro excluded by owner instruction', at)
        if not apply:
            c.rollback()
    return report
