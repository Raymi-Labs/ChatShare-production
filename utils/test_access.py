"""Explicit registered-user testing grants; no Orders, Seats or trial charges.

Operator-only CLI writes grants. Browser requests cannot create or change them.
Every Chat authorization checks the grant and current account again.
"""
from contextlib import closing
from dataclasses import asdict, dataclass
import json
import sqlite3
import time

from utils import store

PREFIX = 'chat.test-access.v1:'
# Keep the original shared IDs so existing grants and history remain valid.
EIDS = {eid: tier for tier in ('plus', 'pro')
        for eid in ('test:' + tier, 'test:' + tier + ':solo')}


def mode(eid):
    if eid not in EIDS:
        return None
    return 'solo' if eid.endswith(':solo') else 'shared'


def _eid(tier, mode):
    if tier not in ('plus', 'pro') or mode not in ('shared', 'solo'):
        raise ValueError('Invalid test tier or mode')
    return 'test:' + tier + (':solo' if mode == 'solo' else '')


@dataclass(frozen=True)
class Grant:
    account_id: str
    generation: int
    enabled: bool


def _key(uid, eid):
    return PREFIX + uid + ':' + eid.removeprefix('test:')


def read(conn, uid, eid):
    tier = EIDS.get(eid)
    if not tier:
        return None
    row = conn.execute('SELECT value FROM meta WHERE key=?', (_key(uid, eid),)).fetchone()
    if not row:
        return None
    try:
        value = json.loads(row[0])
        if (not isinstance(value, dict) or not isinstance(value.get('account_id'), str)
                or not value['account_id'] or type(value.get('generation')) is not int
                or not 1 <= value['generation'] < 2**63 - 1 or type(value.get('enabled')) is not bool):
            return None
        return Grant(value['account_id'], value['generation'], value['enabled'])
    except (TypeError, ValueError):
        return None


def live(conn, uid, eid, now, *, new_entry=False):
    grant = read(conn, uid, eid)
    if not grant or not grant.enabled:
        return None
    user = conn.execute('SELECT seed,status FROM user_auth WHERE user_id=?', (uid,)).fetchone()
    account = conn.execute('SELECT token,plan_type,status FROM accounts WHERE account_id=?',
                           (grant.account_id,)).fetchone()
    if not user or user[1] != 'active' or not account or account[1:] != (EIDS[eid], 'healthy'):
        return None
    from utils.seed_lifecycle import _account_occupancy, _candidate_denial
    # The pool can sell an idle account as exclusive later. A test cookie must
    # not continue sharing that account merely because it was issued earlier.
    occupying, exclusive = _account_occupancy(conn, account[0], '', now)
    if exclusive or (mode(eid) == 'solo' and occupying):
        return None
    if new_entry:
        denial = _candidate_denial(conn, account[0], EIDS[eid], user[0], 0, 'shared', now, trial=True)
        if denial:
            return None
    return grant


def grant(email, tier, *, mode='shared'):
    eid = _eid(tier, mode)
    # The legacy Antiban package initializes SQLite on its first import.
    # Complete that import before acquiring the non-reentrant store lock.
    import utils.antiban
    now = int(time.time())
    try:
        with store._WRITE_LOCK, closing(store._connect()) as conn:
            conn.execute('BEGIN IMMEDIATE')
            user = conn.execute('SELECT user_id,seed,status FROM user_auth WHERE email=?', (email,)).fetchone()
            if not user or user[2] != 'active':
                raise ValueError('An active registered user is required')
            previous = read(conn, user[0], eid)
            from utils.seed_lifecycle import _candidate_denial, _account_occupancy
            candidates = conn.execute('SELECT account_id,token FROM accounts WHERE plan_type=? ORDER BY account_id', (tier,)).fetchall()
            candidates.sort(key=lambda row: row[0] != (previous.account_id if previous else None))
            account = next((aid for aid, token in candidates if not _candidate_denial(
                conn, token, tier, user[1], 0, 'shared', now, trial=True)
                and (mode != 'solo' or not _account_occupancy(conn, token, '', now)[0])), None)
            if not account:
                raise ValueError('No healthy account is available for this test mode')
            if previous and previous.enabled and previous.account_id == account:
                return previous
            value = Grant(account, previous.generation + 1 if previous else 1, True)
            conn.execute('INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                         (_key(user[0], eid), json.dumps(asdict(value))))
            conn.commit()
            return value
    except sqlite3.Error as exc:
        raise store.StoreError('Test access storage unavailable') from exc


def revoke(email, tier, *, mode='shared'):
    eid = _eid(tier, mode)
    try:
        with store._WRITE_LOCK, closing(store._connect()) as conn:
            conn.execute('BEGIN IMMEDIATE')
            user = conn.execute('SELECT user_id FROM user_auth WHERE email=?', (email,)).fetchone()
            previous = read(conn, user[0], eid) if user else None
            if previous:
                value = Grant(previous.account_id, previous.generation + 1, False)
                conn.execute('UPDATE meta SET value=? WHERE key=?', (json.dumps(asdict(value)), _key(user[0], eid)))
            conn.commit()
    except sqlite3.Error as exc:
        raise store.StoreError('Test access storage unavailable') from exc


def entries(email):
    try:
        with closing(store._connect()) as conn:
            user = conn.execute('SELECT user_id,status FROM user_auth WHERE email=?', (email,)).fetchone()
            if not user or user[1] != 'active':
                return []
            return [dict(tier=tier, mode=mode(eid), label=tier.title(),
                         mode_label='独享' if mode(eid) == 'solo' else '拼车',
                         entry_url='/chat/enter/' + eid)
                    for eid, tier in EIDS.items() if (g := read(conn, user[0], eid)) and g.enabled]
    except sqlite3.Error as exc:
        raise store.StoreError('Test access storage unavailable') from exc


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('grant', 'revoke'))
    parser.add_argument('email')
    parser.add_argument('--tier', choices=('plus', 'pro', 'both'), default='both')
    parser.add_argument('--mode', choices=('shared', 'solo', 'both'), default='shared')
    args = parser.parse_args()
    store.init_db()
    for tier in ('plus', 'pro') if args.tier == 'both' else (args.tier,):
        for selected_mode in ('shared', 'solo') if args.mode == 'both' else (args.mode,):
            (grant if args.action == 'grant' else revoke)(args.email, tier, mode=selected_mode)
            print(tier + '/' + selected_mode + ': ' + args.action + ' complete; no formal seat allocated')
