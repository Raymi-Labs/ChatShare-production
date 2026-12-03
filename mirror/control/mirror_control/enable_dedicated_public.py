"""Enable a health-verified, empty staged Plus identity as the sole public pool."""
import argparse
import json
from pathlib import Path

from . import audit, clock, commerce, serviceability
from . import public_pool_policy as policy
from .db import Db


def enable_on(c, aid, at, *, apply=False):
    row = serviceability.get_on(c, aid, at=at)
    if (not row or row['tier'] not in ('free', 'plus', 'pro')
            or row['purpose']!='off' or row['health_state']!='ok'
            or not row['health_checked_at'] or not 0 <= at-row['health_checked_at'] <= 900
            or commerce.occupied_on(c,aid,at) or commerce.tasks_pending_on(c,aid)
            or c.execute('SELECT 1 FROM commerce_exclusive_owners WHERE account_id=?',(aid,)).fetchone()
            or c.execute('SELECT 1 FROM pool_leases WHERE account_id=?',(aid,)).fetchone()):
        raise ValueError('public_destination_not_staged_healthy_empty')
    if policy.active_on(c) or policy.sites_on(c):
        raise ValueError('serving_policy_already_configured')
    commercial = [r[0] for r in c.execute("""SELECT a.account_id FROM accounts a JOIN commerce_inventory i USING(account_id)
        WHERE a.status='active' AND a.purpose='paid'""")]
    if not commercial:
        raise ValueError('commercial_roster_empty')
    if apply:
        for account_id in commercial:
            policy.set_site_on(c,account_id,'commercial',at)
        policy.set_site_on(c,aid,'public',at)
        policy.activate_on(c,at,ignore_off_terminal=True)
        c.execute("UPDATE accounts SET purpose='paid',updated_at=? WHERE account_id=?",(at,aid))
        audit.record_on(c,'production-operator','public.dedicated.enable',aid,'Plus capacity=6',at)
    return dict(state='applied' if apply else 'ready', commercial=len(commercial), public_capacity=6)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',type=Path,required=True)
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('account_id')
    args=parser.parse_args()
    if not args.db.is_file():
        parser.error('existing control database required')
    db=Db(args.db)
    try:
        def operation(c):
            if args.apply:
                return enable_on(c,args.account_id,clock.now(),apply=True)
            c.execute('SAVEPOINT preview_public')
            try:
                result = enable_on(c,args.account_id,clock.now(),apply=True)
                return {**result,'state':'ready'}
            finally:
                c.execute('ROLLBACK TO preview_public')
                c.execute('RELEASE preview_public')
        print(json.dumps(db.write_now(operation)))
    except ValueError as exc:
        parser.exit(1,str(exc)+'\n')
    finally:
        db.close()


if __name__ == '__main__':
    main()
