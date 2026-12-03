"""Revalidate stored source credentials; preview by default, no checkpoint reads.

Run with carpool and mirror-mvp on PYTHONPATH. Never print captured exceptions:
upstream libraries may include credential-bearing URLs or response bodies.
"""
import argparse
import asyncio
import json
import os
import sqlite3
import time
from pathlib import Path

from carpool import accounts, identity


class Refused(ValueError):
    pass


def snapshot(conn, account_id):
    row = accounts.get_on(conn, account_id)
    if row['status'] != 'active' or row['tier'] != 'pro':
        raise Refused('active_pro_required')
    profile = identity.from_row(row)
    if profile is None or not row['slot_id']:
        raise Refused('profile_missing')
    cred = conn.execute('SELECT * FROM account_credentials WHERE account_id=? ORDER BY version DESC LIMIT 1', (account_id,)).fetchone()
    route = conn.execute('SELECT * FROM egress WHERE egress_id=?', (row['egress_id'],)).fetchone()
    if not cred or cred['binding_revision'] != row['binding_revision']:
        raise Refused('credential_binding_mismatch')
    if not route or route['state'] == 'off' or not route['exit_ip']:
        raise Refused('egress_unavailable')
    if row['client_egress_id'] != row['egress_id']:
        raise Refused('profile_egress_mismatch')
    if conn.execute("SELECT 1 FROM slot_jobs WHERE account_id=? AND state IN ('queued','running')", (account_id,)).fetchone():
        raise Refused('export_busy')
    if conn.execute("SELECT 1 FROM public_slot_operations WHERE slot_id=? AND state IN ('queued','running')", (row['slot_id'],)).fetchone():
        raise Refused('slot_busy')
    if conn.execute("SELECT 1 FROM chrome_imports WHERE slot_id=? AND state NOT IN ('committed','cancelled','expired','failed') AND expires_at>?", (row['slot_id'], int(time.time()))).fetchone():
        raise Refused('import_busy')
    policy = conn.execute('SELECT * FROM public_slots WHERE slot_id=?', (row['slot_id'],)).fetchone()
    if policy and policy['state'] != 'ready':
        raise Refused('slot_unavailable')
    return {'account': dict(row), 'credential': dict(cred), 'route': dict(route),
            'slot_policy': dict(policy) if policy else None}


async def verify(captured, validator=None):
    from carpool.export_validation import CapturedCookies
    from mirror.config import session_cookies
    from mirror.import_validation import validate
    a, c, r = (captured[k] for k in ('account', 'credential', 'route'))
    jar = CapturedCookies()
    jar.update(json.loads(c['jar'] or '{}'))
    jar.update(session_cookies(c['session_token']))
    jar.expires = json.loads(c['cookie_expires'] or '{}')
    return await (validator or validate)(
        {}, json.loads(a['client_profile']), jar, r['url'], a['account_id'],
        a['tier'], r['exit_ip'], expected_email=a['upstream_email'])


def commit_on(conn, captured, proof, expected_version, expected_binding, at):
    a, c, r = (captured[k] for k in ('account', 'credential', 'route'))
    if c['version'] != expected_version or a['binding_revision'] != expected_binding:
        raise Refused('reviewed_fence_mismatch')
    if snapshot(conn, a['account_id']) != captured:
        raise Refused('facts_changed')
    who = proof['identity']
    if (who['account_id'] != a['account_id'] or who['plan'] != a['tier']
            or proof['profile'] != json.loads(a['client_profile'])
            or proof['exit_ip'] != r['exit_ip']
            or (a['upstream_email'] and who['email'].casefold() != a['upstream_email'].casefold())):
        raise Refused('proof_mismatch')
    version = accounts.put_credentials_on(
        conn, a['account_id'], jar=proof['jar'], user_agent=proof['profile']['user_agent'],
        originator='chatgpt.com', cookie_expires=proof['cookie_expires'],
        binding_revision=expected_binding, at=at)
    conn.execute('INSERT INTO audit_events(actor,action,target,detail,created_at) VALUES (?,?,?,?,?)',
        ('operator-approved-recovery', 'public.credentials.revalidate', a['account_id'],
         f'Stored source revalidated: v{expected_version} -> v{version}; binding unchanged; checkpoint failure cause unproven', at))
    return version


def backup(conn, path):
    # Exclusive creation refuses overwrite; no credentials ever enter stdout.
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    dest = sqlite3.connect(path)
    try:
        conn.backup(dest)
        if dest.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise Refused('backup_invalid')
    finally:
        dest.close()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('database', type=Path)
    p.add_argument('account_id')
    p.add_argument('--apply', action='store_true')
    p.add_argument('--expected-version', type=int)
    p.add_argument('--expected-binding', type=int)
    p.add_argument('--backup', type=Path)
    args = p.parse_args()
    if args.apply and (args.expected_version is None or args.expected_binding is None or args.backup is None):
        p.error('apply requires reviewed version, binding and a new backup path')
    conn = sqlite3.connect(args.database.resolve().as_uri() + '?mode=' + ('rw' if args.apply else 'ro'), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        captured = snapshot(conn, args.account_id)
        if args.apply and (captured['credential']['version'] != args.expected_version or captured['account']['binding_revision'] != args.expected_binding):
            raise Refused('reviewed_fence_mismatch')
        proof = asyncio.run(verify(captured))
        result = {'mode': 'apply' if args.apply else 'preview', 'validated': True,
                  'version': captured['credential']['version'],
                  'binding_revision': captured['account']['binding_revision']}
        if args.apply:
            backup(conn, args.backup)
            conn.execute('BEGIN IMMEDIATE')
            result['new_version'] = commit_on(conn, captured, proof, args.expected_version, args.expected_binding, int(time.time()))
            conn.commit()
        print(json.dumps(result))
    except Exception as error:
        conn.rollback()
        # Refused strings are local constants; all upstream failures are redacted.
        print(json.dumps({'validated': False, 'error': str(error) if isinstance(error, Refused) else 'revalidation_failed'}))
        return 1
    finally:
        conn.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
