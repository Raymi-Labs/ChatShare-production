"""Audited operator paths; no web bypass and no payment-provider mutations."""
import argparse
import csv
import json
import sqlite3
import time
from pathlib import Path

from .db import Database


async def compensate(db,mirror,*,entitlement_id,seconds,reference,actor,reason,at,expected_expires_at=None):
    """Journal intent before remote mutation; replay with the same immutable reference."""
    import hashlib
    if type(seconds) is not int or not 0<seconds<=2592000 or not 1<=len(reference)<=128 or not actor.strip() or len(actor)>128 or not reason.strip() or len(reason)>500:
        raise ValueError('invalid compensation')
    with db.transaction() as c:
        c.execute("CREATE TABLE IF NOT EXISTS compensation_intents(reference TEXT PRIMARY KEY,entitlement_id TEXT NOT NULL,grant_id TEXT NOT NULL,seconds INTEGER NOT NULL,expected_expires_at INTEGER NOT NULL,actor TEXT NOT NULL,reason TEXT NOT NULL,request_key TEXT NOT NULL,state TEXT NOT NULL,created_at INTEGER NOT NULL)")
        row=c.execute('SELECT * FROM compensation_intents WHERE reference=?',(reference,)).fetchone()
        if row:
            if any(row[k]!=v for k,v in dict(entitlement_id=entitlement_id,seconds=seconds,actor=actor,reason=reason).items()):raise ValueError('reference conflict')
            intent=dict(row)
            if intent['state']=='applied':return 'already applied'
        else:
            e=c.execute('SELECT * FROM entitlements WHERE id=?',(entitlement_id,)).fetchone()
            if not e:raise ValueError('entitlement not found')
            if e['status']=='revoked':raise ValueError('revoked entitlement')
            if expected_expires_at is not None and e['expires_at']!=expected_expires_at:
                raise ValueError('entitlement changed before compensation')
            intent=dict(reference=reference,entitlement_id=entitlement_id,grant_id=e['grant_id'],seconds=seconds,expected_expires_at=e['expires_at'],actor=actor,reason=reason,request_key='compensation:'+hashlib.sha256(reference.encode()).hexdigest(),state='pending',created_at=at)
            c.execute('INSERT INTO compensation_intents VALUES (?,?,?,?,?,?,?,?,?,?)',tuple(intent.values()))
            Database.audit(c,actor,'compensation.pending',entitlement_id,reason,at)
    # Network failure leaves a recoverable intent; no local entitlement success is reported.
    result=await mirror.compensate(intent['grant_id'],seconds,intent['expected_expires_at'],intent['request_key'],actor,reason)
    with db.transaction() as c:
        e=c.execute('SELECT * FROM entitlements WHERE id=?',(entitlement_id,)).fetchone()
        if (not e or e['grant_id']!=intent['grant_id'] or result.get('grant_id')!=intent['grant_id']
            or result.get('tier')!=e['tier'] or result.get('pool_policy')!=e['pool_policy']
            or type(result.get('expires_at')) is not int or result['expires_at']<intent['expected_expires_at']+seconds
            or type(result.get('retain_until')) is not int or result['retain_until']<result['expires_at']
            or result.get('released_at') is not None):raise ValueError('mirror compensation response mismatch; intent pending')
        row=c.execute('SELECT state FROM compensation_intents WHERE reference=?',(reference,)).fetchone()
        if row['state']=='applied':return 'already applied'
        if e['status']=='revoked':raise ValueError('entitlement revoked locally; manual reconciliation required')
        # A concurrent renewal may already be newer than this replayed response.
        if e['expires_at']<=result['expires_at']:
            c.execute("UPDATE entitlements SET expires_at=?,retain_until=?,status='active',updated_at=? WHERE id=?",(result['expires_at'],result['retain_until'],at,entitlement_id))
        c.execute("UPDATE compensation_intents SET state='applied' WHERE reference=?",(reference,))
        Database.audit(c,actor,'compensation.applied',entitlement_id,reason,at)
    return 'applied'

async def run_compensation(db,args,at):
    from .adapters import MirrorClient
    from .config import Settings
    settings=Settings.load()
    if Path(settings.database_path).resolve()!=Path(args.database).resolve():raise ValueError('configured database must match --database')
    mirror=MirrorClient(settings)
    try:return await compensate(db,mirror,entitlement_id=args.entitlement_id,seconds=args.seconds,reference=args.reference,actor=args.actor,reason=args.reason,at=at)
    finally:await mirror.close()

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database',required=True)
    sub=parser.add_subparsers(dest='command',required=True)
    admin=sub.add_parser('set-admin');admin.add_argument('--email',required=True);admin.add_argument('--disable',action='store_true');admin.add_argument('--actor',required=True)
    audit=sub.add_parser('audit');audit.add_argument('--object-id',required=True)
    migration=sub.add_parser('import-migration-review');migration.add_argument('--csv',required=True);migration.add_argument('--actor',required=True)
    adjustments=sub.add_parser('record-refund');adjustments.add_argument('--order-id',required=True);adjustments.add_argument('--cents',type=int,required=True);adjustments.add_argument('--reason',required=True);adjustments.add_argument('--reference',required=True);adjustments.add_argument('--actor',required=True)
    compensation=sub.add_parser('compensate')
    for name in ('entitlement-id','reference','actor','reason'):compensation.add_argument('--'+name,required=True)
    compensation.add_argument('--seconds',type=int,required=True)
    backup=sub.add_parser('backup');backup.add_argument('--destination',required=True)
    args=parser.parse_args();db=Database(args.database);at=int(time.time())
    def audit_v2(action,object_type,object_id,**detail):
        # Logging v2 append-only audit next to the business DB; operator actions are admin facts.
        from . import auditlog
        conn=auditlog.connect(Path(args.database).with_name('audit.sqlite3'))
        try:auditlog.append(conn,actor='operator:'+args.actor if hasattr(args,'actor') else 'operator',action=action,
                            object_type=object_type,object_id=object_id,detail=detail,at=at)
        finally:conn.close()
    if args.command=='set-admin':
        with db.transaction() as c:
            u=c.execute('SELECT id FROM users WHERE email=? AND verified_at>0',(args.email.strip().lower(),)).fetchone()
            if not u:raise SystemExit('verified user not found')
            c.execute('UPDATE users SET is_admin=? WHERE id=?',(0 if args.disable else 1,u['id']))
            Database.audit(c,args.actor,'admin.role',u['id'],'disabled' if args.disable else 'enabled',at)
        audit_v2('admin.action','user',u['id'],op='admin.role',enabled=not args.disable)
        print('admin role updated for verified user')
    elif args.command=='audit':
        print(json.dumps(db.query('SELECT action,reason,at FROM audit WHERE object_id=? ORDER BY at',(args.object_id,)),ensure_ascii=False))
    elif args.command=='import-migration-review':
        # Metadata only: explicitly does not create users, entitlements or touch mirror accounts.
        with open(args.csv,newline='',encoding='utf-8-sig') as f:rows=list(csv.DictReader(f))
        required={'source_id','user_ref','order_ref','account_ref','promise','state'}
        for row in rows:
            if set(row)!=required or any(len(v)>512 for v in row.values()) or not row['source_id'] or row['state'] not in ('pending','verified','exception'):raise SystemExit('invalid review row')
        with db.transaction() as c:
            for r in rows:
                existing=c.execute('SELECT * FROM migration_rows WHERE source_id=?',(r['source_id'],)).fetchone()
                if existing and any(existing[k]!=v for k,v in r.items()):raise SystemExit('existing review row conflicts; resolve manually')
                c.execute('INSERT OR IGNORE INTO migration_rows VALUES (?,?,?,?,?,?,?)',tuple(r[k] for k in ('source_id','user_ref','order_ref','account_ref','promise','state'))+(at,))
            Database.audit(c,args.actor,'migration.review_import','batch',f'{len(rows)} metadata rows; no entitlement mutation',at)
        print(f'{len(rows)} review rows imported; no accounts moved')
    elif args.command=='record-refund':
        if args.cents<=0 or len(args.reason)>500 or not args.reason or len(args.reference)>128:raise SystemExit('invalid refund record')
        with db.transaction() as c:
            existing=c.execute('SELECT * FROM manual_adjustments WHERE id=?',(args.reference,)).fetchone()
            if existing:
                if existing['order_id']!=args.order_id or existing['amount']!=args.cents or existing['kind']!='refund_record':raise SystemExit('reference conflict')
                print('refund already recorded');return
            o=c.execute('SELECT * FROM orders WHERE id=?',(args.order_id,)).fetchone()
            if not o or o['paid_at'] is None:raise SystemExit('verified paid order required')
            total=c.execute("SELECT COALESCE(SUM(amount),0) FROM manual_adjustments WHERE order_id=? AND kind='refund_record'",(args.order_id,)).fetchone()[0]
            if total+args.cents>o['price_cents']:raise SystemExit('refund exceeds collected amount')
            c.execute('INSERT INTO manual_adjustments VALUES (?,?,?,?,?,?)',(args.reference,args.order_id,'refund_record',args.cents,args.reason,at))
            Database.audit(c,args.actor,'refund.recorded',args.order_id,args.reason,at)
        audit_v2('refund.recorded','order',args.order_id,amount_cents=args.cents,reference=args.reference)
        print('external refund recorded; this command did not send money or alter grant')
    elif args.command=='compensate':
        import asyncio

        from .adapters import MirrorError
        try:outcome=asyncio.run(run_compensation(db,args,at))
        except (ValueError,MirrorError) as exc:raise SystemExit(str(exc)) from None
        if outcome=='applied':audit_v2('entitlement.compensated','entitlement',args.entitlement_id,seconds=args.seconds)
        print('compensation '+outcome)
    elif args.command=='backup':
        dest=Path(args.destination)
        if dest.exists():raise SystemExit('destination exists')
        dest.parent.mkdir(parents=True,exist_ok=True)
        source=db.connect();target=sqlite3.connect(dest)
        try:
            source.backup(target)
            if target.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise SystemExit('backup integrity check failed')
        finally:source.close();target.close()
        dest.chmod(0o600);print('backup verified')

if __name__=='__main__':main()
