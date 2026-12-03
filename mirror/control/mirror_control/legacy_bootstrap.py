"""Offline migration of original Plus inventory and grants, no HTTP interface.

Requires a stopped target mirror. Source credentials stay on the operator host.
Dry-run rolls back all target writes and never changes either source database.
"""
import argparse
import hashlib
import json
import os
import sqlite3
from pathlib import Path

from . import commerce, serviceability
from .db import Db


def readonly(path):
    c=sqlite3.connect(Path(path).resolve(strict=True).as_uri()+'?mode=ro',uri=True)
    c.row_factory=sqlite3.Row;c.execute('BEGIN');return c


def migrate(db, source_path, inventory_path, client, *, at, apply=False):
    source=readonly(source_path);inventory=readonly(inventory_path)
    try:
        users={r[0] for r in source.execute('SELECT DISTINCT user_id FROM orders WHERE paid_at>0 AND amount_minor>0')}
        rights=[dict(r) for r in source.execute("SELECT * FROM entitlements WHERE tier='plus'") if r['user_id'] in users]
        eids={r['entitlement_id'] for r in rights}
        bindings=[dict(r) for r in source.execute('SELECT * FROM seat_bindings') if r['entitlement_id'] in eids]
        account_ids={b['account_id'] for b in bindings}
        if len(users)!=5 or len(account_ids)!=5:raise ValueError('approved cohort changed')
        mapping={}
        def operation(c):
            if c.execute('SELECT COUNT(*) FROM accounts').fetchone()[0]:raise ValueError('empty target inventory required')
            def copy(table,where,args):
                cols={r[1] for r in c.execute('PRAGMA table_info('+table+')')}
                rows=inventory.execute('SELECT * FROM '+table+' WHERE '+where,args).fetchall()
                for r in rows:
                    keys=[k for k in r.keys() if k in cols]
                    if not keys: continue
                    c.execute('INSERT OR IGNORE INTO '+table+' ('+','.join(keys)+') VALUES ('+','.join('?' for k in keys)+')',[r[k] for k in keys])
                return len(rows)
            for aid in sorted(account_ids):
                a=inventory.execute('SELECT * FROM accounts WHERE account_id=?',(aid,)).fetchone()
                if not a or a['tier']!='plus':raise ValueError('original Plus missing')
                live=inventory.execute('SELECT count(*) FROM pb_leases WHERE account_id=? AND released_at IS NULL',(aid,)).fetchone()[0]
                tasks=inventory.execute("SELECT count(*) FROM pb_tasks t JOIN pb_leases l USING(lease_id) WHERE l.account_id=? AND t.state='running'",(aid,)).fetchone()[0]
                if apply and (a['purpose']!='off' or live or tasks):raise ValueError('public account has not drained')
                copy('egress','egress_id=?',(a['egress_id'],))
                copy('slot_snapshots','slot_id=?',(a['slot_id'],))
                copy('accounts','account_id=?',(aid,))
                copy('account_credentials','account_id=? AND version=(SELECT MAX(version) FROM account_credentials WHERE account_id=?)',(aid,aid))
                copy('public_chrome_profiles','slot_id=? AND profile_id=?',(a['slot_id'],a['slot_webchat_id']))
                # Known failed observations stay attached until a real new probe.
                copy('account_health','account_id=?',(aid,))
                c.execute("UPDATE accounts SET purpose='paid' WHERE account_id=?",(aid,))
                if not serviceability.serviceable_on(c,aid):raise ValueError('original identity not serviceable')
                commerce.set_policy_on(c,aid,'shared_5',at)
            for e in rights:
                if e['state']!='active' or e['ends_at']<=at:continue
                bs=[b for b in bindings if b['entitlement_id']==e['entitlement_id'] and b['state'] in ('active','retained')]
                if len(bs)!=1 or e['seats']!=5:raise ValueError('ambiguous active entitlement')
                aid=bs[0]['account_id'];gid='legacy-'+hashlib.sha256(e['entitlement_id'].encode()).hexdigest()[:32]
                subject=commerce._subject(client,e['user_id'])
                if c.execute('SELECT 1 FROM pb_leases WHERE visitor_hash=? AND tier=?',(subject,e['tier'])).fetchone():raise ValueError('duplicate active tier')
                c.execute('INSERT OR IGNORE INTO pb_visitors VALUES (?,?)',(subject,at))
                c.execute('INSERT OR IGNORE INTO pb_owners(visitor_hash,account_id) VALUES (?,?)',(subject,aid))
                owner=c.execute('SELECT id FROM pb_owners WHERE visitor_hash=? AND account_id=?',(subject,aid)).fetchone()[0]
                c.execute('INSERT INTO pb_leases(lease_id,owner_id,visitor_hash,account_id,tier,created_at,activity_at,expires_at) VALUES (?,?,?,?,?,?,?,?)',(gid,owner,subject,aid,e['tier'],at,at,e['ends_at']))
                c.execute('INSERT INTO access_grants VALUES (?,?,?,?,?)',(gid,client,e['user_id'],'legacy:'+e['entitlement_id'],json.dumps([e['entitlement_id'],aid])))
                c.execute('INSERT INTO commerce_grants VALUES (?,?,?)',(gid,'shared_5',e['retained_until']))
                g=commerce.grant_on(c,client,gid)
                mapping[e['entitlement_id']]={'source_account_id':aid,'user_id':e['user_id'],'grant_id':gid,'account_alias':g['account_alias'],'handoff_verified':apply}
            # Every history row is matched to its original concrete binding,
            # including released bindings. Never infer ownership from seat alone.
            imported=0;quarantined=0
            index={'b-'+str(b['id']):b for b in bindings}
            by_id={e['entitlement_id']:e for e in rights}
            for row in source.execute('SELECT * FROM conversations'):
                if row['user_id'] not in users or row['account_id'] not in account_ids:continue
                b=index.get(row['binding_id']);e=by_id.get(b['entitlement_id']) if b else None
                if not b or not e or e['user_id']!=row['user_id'] or b['account_id']!=row['account_id'] or b['seat']!=row['seat'] or row['mode']!='writable':
                    quarantined+=1;continue
                if source.execute('SELECT count(*) FROM conversations WHERE account_id=? AND conv_id=?',(row['account_id'],row['conv_id'])).fetchone()[0]!=1:raise ValueError('ambiguous history ownership')
                subject=commerce._subject(client,row['user_id'])
                c.execute('INSERT OR IGNORE INTO pb_visitors VALUES (?,?)',(subject,at))
                c.execute('INSERT OR IGNORE INTO pb_owners(visitor_hash,account_id) VALUES (?,?)',(subject,row['account_id']))
                owner=c.execute('SELECT id FROM pb_owners WHERE visitor_hash=? AND account_id=?',(subject,row['account_id'])).fetchone()[0]
                c.execute('INSERT INTO pb_content VALUES (?,?,?,?)',(row['account_id'],row['conv_id'],owner,row['created_at']));imported+=1
            if c.execute('PRAGMA foreign_key_check').fetchall():raise ValueError('target foreign key failure')
            return dict(users=len(users),accounts=len(account_ids),grants=len(mapping),history_verified=imported,history_quarantined=quarantined,applied=apply)
        if apply:return db.write_now(operation),mapping
        c=db._connect()
        try:
            c.execute('BEGIN IMMEDIATE')
            return operation(c),mapping
        finally:c.rollback()
    finally:source.close();inventory.close()


def main():
    import time
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('database','source','inventory','mapping','client'):p.add_argument('--'+name,required=True)
    p.add_argument('--apply',action='store_true');p.add_argument('--confirm-mirror-stopped',action='store_true');args=p.parse_args()
    if args.apply and not args.confirm_mirror_stopped:p.error('stop target mirror first')
    if args.apply and Path(args.mapping).exists():p.error('mapping output already exists')
    db=Db(args.database)
    try:
        result,mapping=migrate(db,args.source,args.inventory,args.client,at=int(time.time()),apply=args.apply)
        if args.apply:
            with open(args.mapping,'x') as f:os.chmod(args.mapping,0o600);json.dump(mapping,f)
        print(json.dumps(result))
    finally:db.close()

if __name__=='__main__':main()
