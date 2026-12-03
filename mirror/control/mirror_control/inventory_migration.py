"""Audited dynamic-inventory transition; never restores DB snapshots or moves users.

Run with sales/control writers stopped. Plan is strictly read-only, including on
an old-schema database. Apply installs additive schema and changes inventory in
one BEGIN IMMEDIATE transaction. Rollback prepares a legacy-code-compatible
static policy for each registered account without overwriting new grants.
"""
import argparse
import json
import sqlite3

from . import audit, clock, commerce
from .db import Db


def plan_on(c, at):
    rows=[]
    for a in c.execute("SELECT a.account_id,a.tier,a.status,p.pool_policy FROM accounts a LEFT JOIN commerce_policies p USING(account_id) WHERE a.purpose='paid' AND a.tier IN ('plus','pro') ORDER BY a.account_id"):
        aid=a['account_id'];policy=a['pool_policy'];occupied=commerce.occupied_on(c,aid,at)
        pending=commerce.tasks_pending_on(c,aid)
        kinds={r[0] for r in c.execute("SELECT DISTINCT g.pool_policy FROM pb_leases l JOIN commerce_grants g ON g.grant_id=l.lease_id WHERE l.account_id=? AND ((l.released_at IS NULL AND l.expires_at>?) OR (g.retain_until>? AND l.release_reason IN ('','expired'))) UNION SELECT pool_policy FROM commerce_reservations WHERE account_id=? AND state='reserved' AND reserved_until>?",(aid,at,at,aid,at))}
        legacy=c.execute("SELECT COUNT(*) FROM pb_leases l LEFT JOIN commerce_grants g ON g.grant_id=l.lease_id WHERE l.account_id=? AND l.released_at IS NULL AND l.expires_at>? AND g.grant_id IS NULL",(aid,at)).fetchone()[0]
        error=None
        if legacy:error='noncommercial_active_grant'
        elif kinds and (len(kinds)!=1 or policy not in kinds):error='mixed_or_missing_policy'
        elif occupied and policy not in commerce.LIMITS:error='unknown_occupied_policy'
        elif policy in commerce.LIMITS and occupied>commerce.LIMITS[policy]:error='over_capacity'
        if error:action='blocked'
        elif occupied or pending:action='preserve'
        elif policy=='exclusive':
            history=c.execute('SELECT 1 FROM pb_leases WHERE account_id=? LIMIT 1',(aid,)).fetchone()
            owner=c.execute('SELECT 1 FROM commerce_exclusive_owners WHERE account_id=?',(aid,)).fetchone()
            clean=c.execute('SELECT 1 FROM commerce_hygiene_checks WHERE account_id=?',(aid,)).fetchone()
            action='unassign' if (not history and not owner) or (clean and not owner) else 'quarantine_exclusive'
        else:action='unassign'
        rows.append({'account_id':aid,'tier':a['tier'],'prior_policy':policy,'occupied':occupied,
            'tasks_pending':pending,'action':action,'error':error})
    return {'accounts':rows,'counts':{key:sum(r['action']==key for r in rows)
        for key in ('unassign','preserve','quarantine_exclusive','blocked')}}


def apply_on(c,migration_id,operator,at):
    prior=c.execute('SELECT state,manifest FROM commerce_inventory_migrations WHERE migration_id=?',(migration_id,)).fetchone()
    if prior:
        if prior['state']!='applied':raise ValueError('migration_already_rolled_back')
        return json.loads(prior['manifest'])
    plan=plan_on(c,at)
    if plan['counts']['blocked']:raise ValueError('inventory_audit_blocked')
    for row in plan['accounts']:
        aid=row['account_id'];commerce.enroll_on(c,aid,at)
        if row['action']=='unassign':commerce._set_type_on(c,aid,None,at)
    c.execute('INSERT INTO commerce_inventory_migrations VALUES (?,?,?,?)',
        (migration_id,'applied',json.dumps(plan),at))
    audit.record_on(c,operator,'commerce.dynamic.apply',migration_id,'inventory audited and enrolled',at)
    return plan


def rollback_on(c,migration_id,operator,at):
    previous=c.execute('SELECT state,manifest FROM commerce_inventory_migrations WHERE migration_id=?',(migration_id,)).fetchone()
    if not previous:raise ValueError('migration_not_found')
    if previous['state']=='rolled_back':return {'state':'rolled_back','changed':0}
    plan=plan_on(c,at)
    if plan['counts']['blocked']:raise ValueError('inventory_audit_blocked')
    before={r['account_id']:r['prior_policy'] for r in json.loads(previous['manifest'])['accounts']}
    changed=0
    # Preserve every post-migration live type. Only unassigned accounts need an
    # explicit fallback because old software cannot see the shared bottom pool.
    for row in c.execute('SELECT i.account_id,p.pool_policy FROM commerce_inventory i LEFT JOIN commerce_policies p USING(account_id)').fetchall():
        if row['pool_policy'] is not None:continue
        aid=row['account_id']
        if commerce.occupied_on(c,aid,at) or commerce.tasks_pending_on(c,aid):raise ValueError('untyped_account_busy')
        fallback=before.get(aid) if before.get(aid) in commerce.SHARED else 'shared_5'
        commerce._set_type_on(c,aid,fallback,at);changed+=1
    c.execute("UPDATE commerce_inventory_migrations SET state='rolled_back',updated_at=? WHERE migration_id=?",(at,migration_id))
    audit.record_on(c,operator,'commerce.dynamic.rollback',migration_id,'static compatibility policies prepared; grants untouched',at)
    return {'state':'rolled_back','changed':changed}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database',required=True)
    parser.add_argument('--action',choices=['plan','apply','rollback'],default='plan')
    parser.add_argument('--migration-id',default='dynamic-shared-20261027')
    parser.add_argument('--operator',default='operator')
    args=parser.parse_args()
    if args.action=='plan':
        from pathlib import Path
        c=sqlite3.connect(Path(args.database).resolve().as_uri()+'?mode=ro',uri=True);c.row_factory=sqlite3.Row
        try:result=plan_on(c,clock.now())
        finally:c.close()
    else:
        db=Db(args.database)
        try:
            db.migrate()
            action=apply_on if args.action=='apply' else rollback_on
            result=db.write_now(lambda c:action(c,args.migration_id,args.operator,clock.now()))
        finally:db.close()
    print(json.dumps(result,ensure_ascii=False))

if __name__=='__main__':main()
