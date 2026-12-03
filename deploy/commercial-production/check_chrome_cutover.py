"""Read-only gate for switching ChatShare's observers to managed Chrome.

Does not connect to upstream, read credentials, manage slots, or authorize
deleting the compatibility path. Run against both owning databases.
"""
import argparse
import json
import re
import sqlite3
import stat
import time
from collections import Counter
from contextlib import closing
from pathlib import Path


def check(c, site, configured, at):
    if site not in ('commercial', 'public'):
        raise ValueError('site')
    c.execute('BEGIN')
    try:
        slots = {s['slot_id']: s for s in c.execute("""
            SELECT s.slot_id,s.source,s.state,s.proxy_trusted,
                   o.schedulable,o.chrome_ready,o.last_synced_at,
                   CASE WHEN o.last_error='' THEN 0 ELSE 1 END AS observation_error
            FROM public_slots s LEFT JOIN slot_snapshots o USING(slot_id)
        """)}
        accounts = {a['account_id']: a for a in c.execute("""
            SELECT account_id,slot_id,status,purpose,client_profile_source FROM accounts
        """)}
        if site == 'commercial':
            leases = c.execute("""
                SELECT l.account_id FROM pb_leases l LEFT JOIN commerce_grants g ON g.grant_id=l.lease_id
                WHERE (l.released_at IS NULL AND l.expires_at>?)
                   OR (g.retain_until>? AND l.release_reason IN ('','expired'))
            """, (at, at))
        else:
            # Legacy unreleased own leases without quota records are unknown,
            # not safe to retire. External leases are owned by the shared ledger.
            leases = c.execute("""
                SELECT l.account_id FROM pb_leases l LEFT JOIN pb_quota_leases q USING(lease_id)
                WHERE l.released_at IS NULL AND l.external=0
                  AND (q.lease_id IS NULL OR COALESCE(q.deadline,q.reserved_until)>?)
            """, (at,))
        relevant = Counter(r[0] for r in leases)
        task_filter = " AND l.external=0" if site == 'public' else ""
        relevant.update(r[0] for r in c.execute(
            "SELECT l.account_id FROM pb_tasks t JOIN pb_leases l USING(lease_id)"
            " WHERE t.state='running'" + task_filter))
        external = 0
        if site == 'public':
            # Do not demand a local managed slot for a borrowed account. Still
            # stop an owner cutover while a live cross-owner lease/task needs
            # reconciliation with the commercial ledger.
            external = c.execute("""
                SELECT count(*) FROM pb_leases l LEFT JOIN pb_quota_leases q USING(lease_id)
                WHERE l.external=1 AND (
                    (l.released_at IS NULL AND (q.lease_id IS NULL OR COALESCE(q.deadline,q.reserved_until)>?))
                    OR EXISTS (SELECT 1 FROM pb_tasks t WHERE t.lease_id=l.lease_id AND t.state='running')
                )
            """, (at,)).fetchone()[0]
        if site == 'commercial':
            relevant.update(r[0] for r in c.execute("""
                SELECT account_id FROM pool_leases WHERE site='public' AND released_at IS NULL AND expires_at>?
                UNION ALL
                SELECT account_id FROM commerce_reservations WHERE state='reserved' AND reserved_until>?
            """, (at, at)))
        results = []
        by_slot = Counter()
        naked = 0
        for aid, a in accounts.items():
            if (a['status'] != 'active' or a['purpose'] == 'off') and aid not in relevant:
                continue
            sid = a['slot_id']
            if not sid or a['client_profile_source'] != 'linux-chrome':
                naked += 1
            if sid:
                by_slot[sid] += 1
        pending = Counter(r[0] for r in c.execute("""
            SELECT slot_id FROM public_slot_operations WHERE state IN ('queued','running')
        """))
        for sid in sorted(set(by_slot) | configured | set(pending)):
            s = slots.get(sid)
            reasons = []
            if sid not in configured:
                reasons.append('missing_from_allowlist')
            if not s or s['source'] != 'managed':
                reasons.append('not_managed')
            elif s['proxy_trusted']:
                reasons.append('legacy_proxy')
            elif s['state'] != 'ready' or not s['schedulable'] or not s['chrome_ready'] or s['observation_error']:
                reasons.append('slot_not_ready')
            elif not s['last_synced_at'] or not 0 <= at-s['last_synced_at'] < 900:
                reasons.append('observation_stale')
            if pending[sid]:
                reasons.append('slot_operation_pending')
            results.append({'slot': sid, 'account_count': by_slot[sid],
                            'effective_holds_or_tasks': sum(relevant[k] for k,a in accounts.items()
                                                            if a['slot_id']==sid),
                            'blockers': reasons})
        dangling = sum(n for k,n in relevant.items() if k not in accounts)
        ready = bool(configured) and not (naked or dangling or external or any(r['blockers'] for r in results))
        return {'site': site, 'ready': ready, 'at': at, 'accounts_without_chrome': naked,
                'unmapped_holds_or_tasks': dangling, 'external_leases_needing_reconciliation': external,
                'slots': results}
    finally:
        c.rollback()


def check_worker_config(path, db, configured):
    """Validate a candidate's shape without emitting any private values."""
    try:
        mode = path.lstat().st_mode
        if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
            return ['worker_config_permissions']
        config = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(config, dict):
            return ['worker_config_invalid']
        routes = config.get('slot_routes')
        if not isinstance(routes, dict) or any(not isinstance(v, dict) for v in routes.values()):
            return ['worker_allowlist_invalid']
        blockers = []
        if config.get('managed_only') is not True:
            blockers.append('managed_only_not_enabled')
        if set(routes) != configured:
            blockers.append('worker_allowlist_mismatch')
        if any(v.get('relay_socks') for v in routes.values()):
            blockers.append('worker_legacy_relay')
        if not config.get('db') or Path(config['db']).resolve() != db.resolve():
            blockers.append('worker_database_mismatch')
        return blockers
    except (OSError, TypeError, ValueError):
        return ['worker_config_invalid_or_unreadable']


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--site', choices=('commercial','public'), required=True)
    p.add_argument('--db', type=Path, required=True)
    p.add_argument('--slot', action='append', required=True, help='Exact candidate slot allowlist; repeat')
    p.add_argument('--worker-config', type=Path, help='Optional private candidate; run in its mount namespace')
    a = p.parse_args(argv)
    if any(not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', sid) for sid in a.slot):
        p.error('invalid slot identifier')
    try:
        with closing(sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro', uri=True, timeout=2)) as c:
            c.row_factory = sqlite3.Row
            report = check(c,a.site,set(a.slot),int(time.time()))
        if a.worker_config:
            report['worker_config_blockers'] = check_worker_config(a.worker_config,a.db,set(a.slot))
            report['ready'] = report['ready'] and not report['worker_config_blockers']
        else:
            report['database_only'] = True
    except sqlite3.Error:
        print(json.dumps({'site': a.site, 'ready': False, 'error': 'database_or_schema_unavailable'}))
        return 2
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report['ready'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
