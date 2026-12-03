"""One-shot operator cutover for an explicitly approved shared Plus account."""
import argparse
import hashlib
import json
import re
from pathlib import Path

from . import audit, clock, commerce, public_pool_policy, serviceability
from .db import Db


def replace_on(conn, source, destination, count, at, *, actor, confirmation='', apply=False):
    if (source == destination or not all(re.fullmatch(r'[A-Za-z0-9_-]{1,80}', v)
                                         for v in (source,destination,actor))
            or not 1 <= count <= commerce.LIMITS['shared_5']):
        raise ValueError('invalid_replacement')
    old = conn.execute('SELECT tier,status FROM accounts WHERE account_id=?',(source,)).fetchone()
    policy = conn.execute('SELECT pool_policy FROM commerce_policies WHERE account_id=?',(source,)).fetchone()
    new = serviceability.get_on(conn,destination,at=at)
    if not old or tuple(old)!=('plus','active') or not policy or policy[0]!='shared_5':
        raise ValueError('source_changed')
    if (not new or new['tier']!='plus' or new['purpose']!='off'
            or new['client_profile_source']!='linux-chrome'
            or new['health_state']!='ok' or not new['health_checked_at']
            or not 0 <= at-new['health_checked_at'] <= 900):
        raise ValueError('replacement_not_staged_and_healthy')
    sites = public_pool_policy.sites_on(conn)
    if (destination in sites or sites.get(source)=='public'
            or (public_pool_policy.active_on(conn) and sites.get(source)!='commercial')):
        raise ValueError('serving_site_conflict')
    if (conn.execute('SELECT 1 FROM pb_leases WHERE account_id=? LIMIT 1',(destination,)).fetchone()
            or conn.execute('SELECT 1 FROM pb_content WHERE account_id=? LIMIT 1',(destination,)).fetchone()
            or conn.execute('SELECT 1 FROM pb_owners WHERE account_id=? LIMIT 1',(destination,)).fetchone()
            or conn.execute("SELECT 1 FROM pool_archive WHERE resource='accounts' AND target IN (?,?)",
                            (source,destination)).fetchone()
            or commerce.occupied_on(conn,destination,at)):
        raise ValueError('replacement_already_used')
    if any(conn.execute(sql,(source,destination,at)).fetchone() for sql in (
        """SELECT 1 FROM chrome_imports WHERE account_id IN (?,?) AND expires_at>?
           AND state NOT IN ('committed','failed','cancelled','expired') LIMIT 1""",
        """SELECT 1 FROM commerce_reservations WHERE account_id IN (?,?) AND reserved_until>?
           AND state='reserved' LIMIT 1""",
        """SELECT 1 FROM pool_leases WHERE account_id IN (?,?) AND expires_at>?
           AND released_at IS NULL LIMIT 1""",
    )):
        raise ValueError('pending_import_or_reservation')
    if conn.execute("""SELECT 1 FROM pb_tasks JOIN pb_leases USING(lease_id)
          WHERE account_id IN (?,?) AND state='running' LIMIT 1""",(source,destination)).fetchone():
        raise ValueError('running_task')
    grants = conn.execute("""SELECT l.*,g.retain_until,g.pool_policy,a.client_id,a.subject_ref
        FROM pb_leases l JOIN commerce_grants g ON g.grant_id=l.lease_id
        JOIN access_grants a ON a.grant_id=l.lease_id
        WHERE l.account_id=? AND l.released_at IS NULL AND l.expires_at>?
        ORDER BY l.lease_id""",(source,at)).fetchall()
    if (len(grants)!=count or len({g['visitor_hash'] for g in grants})!=count
            or commerce.occupied_on(conn,source,at)!=count
            or any(g['pool_policy']!='shared_5' or g['tier']!='plus'
                   or not g['subject_ref'] or g['client_id'].startswith('local-admin:') for g in grants)):
        raise ValueError('source_seat_set_changed')
    version = hashlib.sha256(json.dumps([source,destination,new['binding_revision'],
        [(g['lease_id'],g['owner_id'],g['expires_at'],g['retain_until']) for g in grants]],
        separators=(',',':')).encode()).hexdigest()
    if not apply:
        return {'state':'ready','seats':len(grants),'confirmation':version}
    if confirmation != version:
        raise ValueError('replacement_snapshot_changed')

    conn.execute("UPDATE accounts SET purpose='paid',revision=revision+1,updated_at=? WHERE account_id=?",
                 (at,destination))
    commerce.set_policy_on(conn,destination,'shared_5',at)
    if sites.get(source)=='commercial':
        public_pool_policy.set_site_on(conn,destination,'commercial',at)
        conn.execute('DELETE FROM account_serving_sites WHERE account_id=?',(source,))
    for grant in grants:
        gid = grant['lease_id']
        historical = 'replaced-' + hashlib.sha256(gid.encode()).hexdigest()
        conn.execute("""INSERT INTO pb_leases (lease_id,owner_id,visitor_hash,account_id,tier,created_at,
            activity_at,expires_at,released_at,release_reason) VALUES (?,?,?,?,?,?,?,?,?,'replaced')""",
            (historical,grant['owner_id'],grant['visitor_hash'],source,grant['tier'],
             grant['created_at'],grant['activity_at'],grant['expires_at'],at))
        conn.execute('UPDATE pb_tickets SET lease_id=? WHERE lease_id=?',(historical,gid))
        conn.execute('UPDATE pb_tasks SET lease_id=? WHERE lease_id=?',(historical,gid))
        owner = conn.execute('INSERT INTO pb_owners (visitor_hash,account_id) VALUES (?,?)',
                             (grant['visitor_hash'],destination)).lastrowid
        conn.execute('UPDATE pb_leases SET account_id=?,owner_id=? WHERE lease_id=?',(destination,owner,gid))
        audit.record_on(conn,actor,'commerce.account_replacement',gid,source+' -> '+destination,at)
    conn.execute("""UPDATE accounts SET status='off',revision=revision+1,serving_revision=serving_revision+1,
                 updated_at=? WHERE account_id=?""",(at,source))
    conn.execute("INSERT INTO pool_archive VALUES ('accounts',?,?)",(source,at))
    audit.record_on(conn,actor,'commerce.account_replacement.batch',source,version,at)
    return {'state':'applied','seats':len(grants),'operation':version}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',type=Path,required=True)
    parser.add_argument('--actor',required=True)
    parser.add_argument('--expected-count',type=int,required=True)
    parser.add_argument('--confirm',default='')
    parser.add_argument('source')
    parser.add_argument('destination')
    args = parser.parse_args()
    if not args.db.is_file():
        parser.error('existing control database required')
    db = Db(args.db)
    try:
        def run(conn):
            if not args.confirm:
                conn.execute('BEGIN')
            try:
                return replace_on(
                    conn,args.source,args.destination,args.expected_count,clock.now(),
                    actor=args.actor,confirmation=args.confirm,apply=bool(args.confirm))
            finally:
                if not args.confirm:
                    conn.rollback()
        print(json.dumps((db.write_now if args.confirm else db.read_now)(run)))
    except ValueError as error:
        parser.exit(1,str(error)+'\n')
    finally:
        db.close()


if __name__ == '__main__':
    main()
