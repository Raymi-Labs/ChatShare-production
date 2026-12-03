"""Confirm an exact QA browser borrow/release in both owning ledgers, read-only."""
import argparse
import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path


def verify(commercial, public, request_id, subject, account, since, at):
    leases = commercial.execute("""
        SELECT lease_id, created_at, expires_at, released_at, release_reason FROM pool_leases
        WHERE site='public' AND request_id=? AND account_id=?
    """, (request_id, account)).fetchall()
    if len(leases) != 1:
        return 'shared_lease_not_found'
    lease, created, expires, released, shared_reason = leases[0]
    if not since <= created <= at or expires <= created:
        return 'shared_lease_wrong_window'
    local = public.execute("""
        SELECT l.created_at,l.released_at,l.release_reason
        FROM pb_leases l JOIN pb_signin_accounts a ON a.visitor_hash=l.visitor_hash
        WHERE l.lease_id=? AND l.account_id=? AND l.external=1 AND a.subject=?
    """, (lease, account, subject)).fetchone()
    if local is None:
        return 'public_lease_not_found_for_actor'
    start, end, reason = local
    # Expiry is a safety net, never evidence of successful explicit return.
    if not (since <= start <= at and end is not None and start <= end <= at and end < expires
            and reason == 'explicit' and shared_reason == 'released'
            and released is not None and created <= released <= at and released < expires):
        return 'explicit_return_not_confirmed'
    return 'returned'


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for site in ('commercial', 'public'):
        p.add_argument('--'+site+'-db', type=Path, required=True)
    p.add_argument('--entry-request', required=True)
    p.add_argument('--subject', required=True, help='Pre-approved acceptance business user ID')
    p.add_argument('--account', required=True, help='Exact selected pool account ID')
    p.add_argument('--since', type=int, required=True, help='Run start, Unix seconds')
    a = p.parse_args()
    at = int(time.time())
    if not re.fullmatch('[0-9a-f]{32}', a.entry_request) or not 0 <= at-a.since <= 3600:
        p.error('expected recent run and 32-hex entry request')
    if any(not re.fullmatch('[A-Za-z0-9_-]{1,80}', v) for v in (a.subject, a.account)):
        p.error('invalid fixture identifiers')

    def open_readonly(path):
        return closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=2))

    try:
        with open_readonly(a.commercial_db) as commercial, open_readonly(a.public_db) as public:
            status = verify(commercial, public, a.entry_request, a.subject, a.account, a.since, at)
    except sqlite3.Error:
        status = 'ledger_unavailable'
    print(json.dumps({'status': status}))
    return 0 if status == 'returned' else 1


if __name__ == '__main__':
    raise SystemExit(main())
