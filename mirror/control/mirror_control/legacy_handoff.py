"""Offline ownership handoff from a reviewed legacy DB snapshot. Dry-run by default.

Run before mirror traffic starts (hydration caches ownership). This command never
copies credentials, changes a grant, or guesses ownership from a reusable seat.
Account/grant transfer is a separate operator step; both databases are local only
for this one-shot operation, never linked by the running services.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

from . import audit, clock, commerce
from .db import Db

FIELDS = {'client_id', 'subject_ref', 'grant_id', 'source_user_id',
          'source_entitlement_id', 'source_account_id'}


def _verified_rows(source, target, mapping):
    if set(mapping) != FIELDS or any(not isinstance(v, str) or not v or len(v)>256 for v in mapping.values()):
        raise ValueError('invalid ownership mapping')
    m = mapping
    old = source.execute('SELECT e.* FROM entitlements e JOIN users u ON u.user_id=e.user_id WHERE e.entitlement_id=? AND e.user_id=?',
                         (m['source_entitlement_id'], m['source_user_id'])).fetchone()
    grant = target.execute('SELECT l.*,g.client_id,g.subject_ref,p.pool_policy,p.retain_until FROM pb_leases l JOIN access_grants g ON g.grant_id=l.lease_id JOIN commerce_grants p ON p.grant_id=l.lease_id WHERE l.lease_id=?', (m['grant_id'],)).fetchone()
    if old is None or grant is None:
        raise ValueError('source entitlement or target grant missing')
    if (grant['client_id'] != m['client_id'] or grant['subject_ref'] != m['subject_ref']
            or grant['account_id'] != m['source_account_id'] or grant['tier'] != old['tier']
            or commerce.LIMITS[grant['pool_policy']] != old['seats']
            or grant['expires_at'] < old['ends_at'] or grant['retain_until'] < old['retained_until']
            or grant['released_at'] is not None):
        raise ValueError('target identity account or paid promise mismatch')
    bindings = source.execute("SELECT * FROM seat_bindings WHERE entitlement_id=? AND state IN ('active','retained')", (m['source_entitlement_id'],)).fetchall()
    if len(bindings) != 1 or bindings[0]['account_id'] != grant['account_id']:
        raise ValueError('original account binding is ambiguous or absent')
    binding = bindings[0]
    # Include rows on this exact old binding even if their user field is wrong;
    # fail on inconsistent evidence instead of silently omitting those histories.
    rows = source.execute('SELECT * FROM conversations WHERE account_id=? AND (user_id=? OR binding_id=?)',
                          (grant['account_id'], m['source_user_id'], 'b-'+str(binding['id']))).fetchall()
    seen = set()
    for r in rows:
        if (r['user_id'] != m['source_user_id'] or r['seat'] != binding['seat']
                or r['binding_id'] != 'b-'+str(binding['id']) or r['mode'] != 'writable'):
            raise ValueError('history ownership or access mode requires manual reconciliation')
        if not isinstance(r['conv_id'],str) or not r['conv_id'] or len(r['conv_id'])>512 or r['conv_id'] in seen:
            raise ValueError('invalid or duplicate source conversation')
        seen.add(r['conv_id'])
        duplicates = source.execute('SELECT COUNT(*) FROM conversations WHERE account_id=? AND conv_id=?', (grant['account_id'],r['conv_id'])).fetchone()[0]
        if duplicates != 1:
            raise ValueError('ambiguous source conversation')
        existing = target.execute('SELECT owner_id FROM pb_content WHERE account_id=? AND content_id=?', (grant['account_id'],r['conv_id'])).fetchone()
        if existing is not None and existing[0] != grant['owner_id']:
            raise ValueError('existing ownership conflict')
    return grant, rows


def import_ownership(db: Db, source_path, mappings, *, actor, at=None, apply=False):
    if not isinstance(mappings,list) or not mappings or not isinstance(actor,str) or not actor.strip():
        raise ValueError('nonempty mapping and operator required')
    source_path = Path(source_path).resolve(strict=True)
    if source_path == db.path.resolve():
        raise ValueError('source and destination must differ')
    at = clock.now() if at is None else at
    source = sqlite3.connect(source_path.as_uri()+'?mode=ro',uri=True)
    source.row_factory = sqlite3.Row
    try:
        source.execute('BEGIN')  # consistent snapshot throughout validation/write
        def operation(c):
            prepared = []; claims = {}; grants = set()
            for mapping in mappings:
                grant, rows = _verified_rows(source,c,mapping)
                if grant['lease_id'] in grants:
                    raise ValueError('duplicate target grant')
                grants.add(grant['lease_id'])
                for row in rows:
                    key = (grant['account_id'],row['conv_id'])
                    if key in claims and claims[key] != grant['owner_id']:
                        raise ValueError('conflicting batch ownership')
                    claims[key] = grant['owner_id']
                prepared.append((mapping,grant,rows))
            checked = sum(len(rows) for _,_,rows in prepared); new = 0
            # Validate the entire batch before any write; caller transaction also
            # rolls back on I/O/constraint failures, including audit failures.
            for mapping,grant,rows in prepared:
                added = 0
                for row in rows:
                    values=(grant['account_id'],row['conv_id'],grant['owner_id'],row['created_at'])
                    present=c.execute('SELECT 1 FROM pb_content WHERE account_id=? AND content_id=?',values[:2]).fetchone()
                    if present:continue
                    added += 1
                    if apply:c.execute('INSERT INTO pb_content VALUES (?,?,?,?)',values)
                new += added
                if apply and added:
                    evidence=json.dumps({'mapping':mapping,'rows':sorted((r['conv_id'],r['binding_id'],r['created_at']) for r in rows)},sort_keys=True,separators=(',',':'))
                    digest=hashlib.sha256(evidence.encode()).hexdigest()
                    audit.record_on(c,actor,'migration.ownership',grant['lease_id'],f'count={added}; evidence_sha256={digest}',at)
            return {'checked':checked,'new':new,'applied':bool(apply)}
        return db.write_now(operation) if apply else db.read_now(operation)
    finally:
        source.rollback();source.close()


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--database',required=True);p.add_argument('--source-snapshot',required=True)
    p.add_argument('--mapping',required=True);p.add_argument('--actor',required=True)
    p.add_argument('--apply',action='store_true');p.add_argument('--confirm-mirror-stopped',action='store_true')
    args=p.parse_args()
    if args.apply and not args.confirm_mirror_stopped:
        p.error('apply requires stopped mirror and --confirm-mirror-stopped')
    if not Path(args.database).is_file():p.error('existing mirror database required')
    db=Db(args.database)
    try:
        rows=json.loads(Path(args.mapping).read_text())
        print(json.dumps(import_ownership(db,args.source_snapshot,rows,actor=args.actor,apply=args.apply)))
    finally:db.close()


if __name__=='__main__':main()
