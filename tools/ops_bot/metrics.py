#!/usr/bin/env python3
"""Aggregate-only snapshot. Failure is unknown, never a fabricated zero."""
import json
import os
import shutil
import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from contracts import backup_age_hours, command, feedback_counts, health_counts, task_counts

B = '/opt/chatshare-commercial-production/business-state/business.sqlite3'
M = '/opt/chatshare-commercial-production/state/mirror.sqlite3'
P = '/home/ubuntu/chatshare-public-benefit/production/site-state/public.sqlite3'
BK = '/var/lib/chatshare-offsite-origin'
OUT = '/opt/hermes-ops/shared/metrics.json'
ET = ZoneInfo('America/New_York')


def ro(path):
    conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=30)
    conn.execute('pragma query_only=1')
    return conn


def paid(conn, lo, hi):
    cents, count = conn.execute('''SELECT coalesce(sum(price_cents),0),count(*)
        FROM payment_events WHERE price_cents>0 AND received_at>=? AND received_at<?''', (lo, hi)).fetchone()
    return {'yuan': round(cents / 100, 2), 'count': count}


def collect(now=None):
    now = int(time.time()) if now is None else now
    now_et = datetime.fromtimestamp(now, ET)
    mid = int(now_et.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    errors = []
    def probe(name, fn):
        try:
            return fn()
        except Exception:
            errors.append(name)
            return None
    def business():
        with ro(B) as c:
            ent = c.execute('''SELECT coalesce(sum(status='active' AND expires_at<=?),0),
                coalesce(sum(status='active' AND expires_at>? AND expires_at<?),0),
                coalesce(sum(status='active' AND expires_at>?),0) FROM entitlements''',
                (now, now, now + 7 * 86400, now)).fetchone()
            return {'paid_all': paid(c, 0, now + 1), 'paid_last_24h': paid(c, now - 86400, now + 1),
                'paid_today_et': paid(c, mid, now + 1), 'paid_last_7d': paid(c, now - 7 * 86400, now + 1),
                'pending_payment_orders': c.execute("SELECT count(*) FROM orders WHERE status='pending_payment'").fetchone()[0],
                'cancelled_orders': c.execute("SELECT count(*) FROM orders WHERE status='cancelled'").fetchone()[0],
                'entitlements': {'expired_but_still_active': ent[0],
                    'expired_status_rows_not_valid_access': ent[0], 'expiring_within_7d': ent[1], 'valid_active': ent[2]}}
    def users():
        with ro(B) as c:
            return dict(zip(('total', 'new_last_24h', 'new_last_7d'), c.execute('''SELECT count(*),
                coalesce(sum(created_at>=?),0),coalesce(sum(created_at>=?),0) FROM users''',
                (now - 86400, now - 7 * 86400)).fetchone(), strict=False))
    def public():
        with ro(P) as c:
            real, synthetic = feedback_counts(c)
            return {'tasks_last_24h': task_counts(c, now - 86400, now),
                'tasks_last_7d': task_counts(c, now - 7 * 86400, now),
                'feedback_new': real, 'feedback_synthetic': synthetic,
                'new_visitors_last_24h': c.execute('SELECT count(*) FROM pb_visitors WHERE created_at>=?', (now - 86400,)).fetchone()[0],
                'queue_pending': c.execute("SELECT count(*) FROM pb_queue WHERE state='pending'").fetchone()[0]}
    def accounts(path):
        with ro(path) as c:
            result = health_counts(c)
            result['oldest_checked_at'] = c.execute('''SELECT min(coalesce(h.checked_at,0))
                FROM accounts a LEFT JOIN account_health h ON h.account_id=a.account_id WHERE a.status='active' ''').fetchone()[0]
            return result
    def stale():
        with ro(M) as c:
            return c.execute("SELECT count(*) FROM commerce_reservations WHERE state='reserved' AND reserved_until<=?", (now,)).fetchone()[0]
    du = shutil.disk_usage('/')
    result = {'generated_at': now_et.isoformat(), 'generated_epoch': now,
        'currency': 'CNY yuan', 'orders': probe('business', business), 'users': probe('users', users),
        'public': probe('public', public), 'accounts': {
            'commercial': probe('commercial_health', lambda: accounts(M)),
            'public_active': probe('public_health', lambda: accounts(P)),
            'expired_reservation_rows_not_occupying': probe('reservations', stale)},
        'server': {'disk_used_pct': du.used * 100 // (du.used + du.free), 'disk_free_gib': du.free >> 30,
            'local_backup_artifact_age_hours': probe('local_backup', lambda: backup_age_hours(BK, now)),
            'offsite_delivery_verified': None, 'restore_verified': None,
            'failed_systemd_units': probe('systemd', lambda: len(command(['systemctl', '--failed', '--no-legend', '--no-pager']).splitlines())),
            'running_containers': probe('docker', lambda: len(command(['docker', 'ps', '-q']).splitlines()))},
        'collection_errors': errors,
        'semantics': {'expired_but_still_active': 'historical status rows; access is denied by expiry',
            'commercial_stale_reservations': 'historical expired rows; no seat occupancy',
            'last_offsite_backup_age_hours': 'unknown without remote acknowledgement',
            'tasks_success': 'completed / (completed + failed), cancellations and unfinished separate'}}
    result['accounts']['commercial_stale_reservations'] = result['accounts']['expired_reservation_rows_not_occupying']
    result['server']['disk_free_gb'] = result['server']['disk_free_gib']
    result['server']['last_offsite_backup_age_hours'] = None
    return result


def main():
    result = collect()
    tmp = OUT + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o644)
    os.replace(tmp, OUT)
    print('metrics_written', 'partial' if result['collection_errors'] else 'complete')


if __name__ == '__main__':
    main()
