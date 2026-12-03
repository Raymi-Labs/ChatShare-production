"""Operator-only temporary seat on the current commercial runtime (no HTTP endpoint)."""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
from pathlib import Path
from uuid import UUID

from . import (
    access,
    audit,
    clock,
    commerce,
    public_drain,
    public_pool_policy,
    runtime,
    serviceability,
)
from .db import Db, queue_audit
from .errors import Denied, SoldOut

CLIENT = 'local-admin:commercial-qa'
TTL = 600
MAX_HEALTH_AGE = 7200


def _run_ref(run_id):
    run = UUID(run_id)
    if run.version != 4 or str(run) != run_id:
        raise ValueError('invalid_qa_run_id')
    return 'qa:' + run_id


def _find_on(c, ref):
    return c.execute(
        'SELECT l.*, g.request_body FROM access_grants g JOIN pb_leases l ON l.lease_id=g.grant_id'
        ' WHERE g.client_id=? AND g.subject_ref=? AND g.request_key=?', (CLIENT, ref, ref)).fetchone()


def require_actor(actor):
    if actor and not re.fullmatch(r'admin:[A-Za-z0-9_-]{1,80}', actor):
        raise ValueError('invalid_qa_actor')


def actor_matches(row, actor):
    recorded = json.loads(row['request_body'])
    return len(recorded) == 2 if not actor else len(recorded) == 3 and recorded[2] == actor


def open_on(c, *, run_id, account_id, instance_id, at, once=False, actor=''):
    """Issue a short entry ticket. Replays cannot change target or extend time."""
    ref = _run_ref(run_id)
    require_actor(actor)
    public_drain.require_open_on(c)
    row = serviceability.get_on(c, account_id, at=at)
    configured = public_pool_policy.commercial_ids_on(c)
    owner = runtime.active_owner_on(c, account_id, at)
    policy = c.execute(
        'SELECT p.pool_policy FROM commerce_policies p JOIN commerce_inventory i USING(account_id)'
        ' WHERE p.account_id=?', (account_id,)).fetchone()
    if (row is None or row['purpose'] != 'paid' or row['tier'] not in ('plus', 'pro')
            or row['client_profile_source'] != 'linux-chrome'
            or row['health_state'] != 'ok'
            or not row['health_checked_at'] or not 0 <= at - row['health_checked_at'] <= MAX_HEALTH_AGE
            or (configured is not None and account_id not in configured)
            or owner is None or owner.instance_id != instance_id
            or policy is None or policy[0] not in commerce.SHARED
            or not c.execute('SELECT 1 FROM commerce_grants g JOIN pb_leases l ON g.grant_id=l.lease_id'
                             ' WHERE l.account_id=? LIMIT 1', (account_id,)).fetchone()
            or c.execute('SELECT 1 FROM commerce_exclusive_owners WHERE account_id=?',
                         (account_id,)).fetchone()):
        raise Denied('qa_account_not_eligible')
    body = json.dumps([account_id, instance_id, *([actor] if actor else [])], separators=(',', ':'))
    old = _find_on(c, ref)
    if old is not None:
        if old['request_body'] != body:
            raise ValueError('qa_target_changed')
        if once:
            raise Denied('qa_offer_already_issued')
        return access.ticket_on(c, CLIENT, old['lease_id'], at)
    if c.execute(
        'SELECT 1 FROM access_grants g JOIN pb_leases l ON l.lease_id=g.grant_id'
        ' WHERE g.client_id=? AND l.released_at IS NULL AND l.expires_at>?', (CLIENT, at)).fetchone():
        raise Denied('qa_run_active')
    if commerce.occupied_on(c, account_id, at) >= commerce.LIMITS[policy[0]]:
        raise SoldOut('qa_account_full')
    digest = commerce._subject(CLIENT, ref)
    c.execute('INSERT INTO pb_visitors VALUES (?,?)', (digest, at))
    owner_id = c.execute('INSERT INTO pb_owners(visitor_hash,account_id) VALUES (?,?)',
                         (digest, account_id)).lastrowid
    gid = secrets.token_urlsafe(24)
    c.execute(
        'INSERT INTO pb_leases(lease_id,owner_id,visitor_hash,account_id,tier,created_at,activity_at,expires_at)'
        ' VALUES (?,?,?,?,?,?,?,?)', (gid, owner_id, digest, account_id, row['tier'], at, at, at+TTL))
    c.execute('INSERT INTO access_grants VALUES (?,?,?,?,?)', (gid, CLIENT, ref, ref, body))
    audit.record_on(c, actor or CLIENT, 'qa_seat.open', account_id, ref, at)
    queue_audit(c, actor=actor or CLIENT, action='seat.assigned', object_type='grant', object_id=gid,
                detail={'account_id':account_id, 'seat':f'pb-{owner_id}', 'operation_id':run_id,
                        'reason':'commercial_qa', 'expires_at':at+TTL}, at=at)
    return access.ticket_on(c, CLIENT, gid, at)


def close_on(c, run_id, at, *, actor=''):
    ref = _run_ref(run_id)
    require_actor(actor)
    row = _find_on(c, ref)
    if row is None or (actor and not actor_matches(row, actor)):
        return {'state':'not_found'}
    if row['released_at'] is None:
        c.execute("UPDATE pb_leases SET released_at=?,release_reason='revoked' WHERE lease_id=?",
                  (at, row['lease_id']))
        audit.record_on(c, actor or CLIENT, 'qa_seat.close', row['account_id'], ref, at)
        queue_audit(c, actor=actor or CLIENT, action='seat.released', object_type='grant', object_id=row['lease_id'],
                    detail={'operation_id':run_id, 'reason':'commercial_qa'}, at=at)
    return {'state':'released'}


def status_on(c, run_id, at, *, actor=''):
    require_actor(actor)
    row = _find_on(c, _run_ref(run_id))
    if not row or (actor and not actor_matches(row, actor)):
        return {'run_id': run_id, 'state': 'not_found'}
    return {'run_id': run_id, 'account_id': row['account_id'], 'expires_at': row['expires_at'],
            'state': ('released' if row['released_at'] is not None else
                      'expired' if row['expires_at'] <= at else 'held')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--actor', default='')
    commands = parser.add_subparsers(dest='command', required=True)
    issue = commands.add_parser('open')
    issue.add_argument('run_id')
    issue.add_argument('account_id')
    issue.add_argument('instance_id')
    issue.add_argument('--ticket-stdout', action='store_true',
                       help='write only the short-lived ticket to a private runner pipe')
    issue.add_argument('--once', action='store_true', help='never issue a replacement for this run')
    commands.add_parser('close').add_argument('run_id')
    commands.add_parser('status').add_argument('run_id')
    args = parser.parse_args()
    if not args.db.is_file():
        parser.error('existing control database required')
    if args.command == 'open' and (not args.ticket_stdout or os.isatty(sys.stdout.fileno())):
        parser.error('a private ticket pipe is required')
    db = Db(args.db)
    try:
        if args.command == 'open':
            def allocate(c):
                at = clock.now()
                instance = args.instance_id
                if instance == 'current' and args.actor and args.once:
                    owner = runtime.active_owner_on(c, args.account_id, at)
                    instance = owner.instance_id if owner else ''
                return open_on(c, run_id=args.run_id, account_id=args.account_id, instance_id=instance,
                               at=at, once=args.once, actor=args.actor)
            result = db.write_now(allocate)
        elif args.command == 'status':
            result = json.dumps(db.read_now(lambda c: status_on(c, args.run_id, clock.now(), actor=args.actor)))
        else:
            result = db.write_now(lambda c: close_on(c, args.run_id, clock.now(), actor=args.actor))['state']
    except (Denied, SoldOut) as exc:
        parser.exit(1, f'{exc}\n')
    except ValueError:
        parser.exit(1, 'invalid or changed QA run\n')
    finally:
        db.close()
    print(result, flush=True)


if __name__ == '__main__':
    main()
