#!/usr/bin/env python3
"""Read-only feedback baseline metrics for the public-benefit service.

Opens both SQLite files with mode=ro and query_only; never writes. Telemetry
queries are bounded by a day window because the telemetry file is large.

usage: feedback_metrics.py --db PUBLIC.sqlite3 [--telemetry PATH] [--days 7] [--tz Asia/Shanghai]
Prints one JSON document. Every metric names its own coverage window.
"""
import argparse
import collections
import json
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

UNHEALTHY = ('session_dead', 'anonymous_credential')
HISTORY_PATH = '/backend-api/conversation/{segment}'
DOWNLOAD_PATH = '/backend-api/files/download/{segment}'


def ro(path):
    conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=30)
    conn.execute('PRAGMA query_only=1')
    return conn


def day_bounds(tz, days, now):
    today = datetime.fromtimestamp(now, tz).replace(hour=0, minute=0, second=0, microsecond=0)
    return [(int((today - timedelta(days=n)).timestamp()), int((today - timedelta(days=n - 1)).timestamp()),
             (today - timedelta(days=n)).strftime('%Y-%m-%d')) for n in range(days, -1, -1)]


def revisit_moves(conn, days):
    """Re-entries by visitors who already owned same-tier content before the lease."""
    first = collections.defaultdict(dict)
    for vh, aid, at in conn.execute('SELECT o.visitor_hash,p.account_id,MIN(p.created_at) FROM pb_content p '
                                    'JOIN pb_owners o ON o.id=p.owner_id GROUP BY 1,2'):
        first[vh][aid] = at
    tier = dict(conn.execute('SELECT account_id,tier FROM accounts'))
    out = []
    for lo, hi, label in days:
        same = moved = 0
        for vh, aid, t, at in conn.execute('SELECT visitor_hash,account_id,tier,created_at FROM pb_leases '
                                           'WHERE created_at>=? AND created_at<?', (lo, hi)):
            prior = [a for a, f in first.get(vh, {}).items() if f < at and tier.get(a) == t]
            if not prior:
                continue
            if aid in prior:
                same += 1
            else:
                moved += 1
        total = same + moved
        out.append({'day': label, 'revisits': total, 'moved': moved,
                    'moved_pct': round(100 * moved / total, 1) if total else None})
    return out


def leases_on_unhealthy(conn, days):
    """New leases created while the account's latest recorded health was unhealthy.

    Only the latest health row exists, so this counts leases after that row's
    checked_at. It is a lower bound when probes are stale.
    """
    bad = {aid: chk for aid, state, chk in conn.execute('SELECT account_id,state,checked_at FROM account_health')
           if state in UNHEALTHY and chk}
    out = []
    for lo, hi, label in days:
        n = 0
        for aid, chk in bad.items():
            n += conn.execute('SELECT COUNT(*) FROM pb_leases WHERE account_id=? AND created_at>=? AND created_at<? '
                              'AND created_at>?', (aid, lo, hi, chk)).fetchone()[0]
        out.append({'day': label, 'new_leases_on_unhealthy': n})
    return out


def health_freshness(conn, now):
    rows = conn.execute("SELECT a.account_id,COALESCE(h.checked_at,0),COALESCE(h.state,'unchecked') FROM accounts a "
                        "LEFT JOIN account_health h ON h.account_id=a.account_id "
                        "WHERE a.status='active' AND a.purpose<>'off'").fetchall()
    newest = max((r[1] for r in rows), default=0)
    return {'active_accounts': len(rows),
            'stale_over_8h': sum(1 for r in rows if r[1] < now - 8 * 3600),
            'unhealthy_active': sum(1 for r in rows if r[2] in UNHEALTHY),
            'newest_check_age_hours': round((now - newest) / 3600, 1) if newest else None}


def telemetry_metrics(tconn, days):
    hist, dl, denied = [], [], collections.Counter()
    per_acct = collections.defaultdict(lambda: [0, 0])
    base = "category='ingress' AND event='http.response' AND at>=? AND at<? AND method='GET' AND path=?"
    for lo, hi, label in days:
        row = tconn.execute('SELECT COUNT(*),COALESCE(SUM(status=429),0) FROM log_events WHERE ' + base,
                            (lo, hi, HISTORY_PATH)).fetchone()
        hist.append({'day': label, 'total': row[0], 'r429': row[1],
                     'r429_pct': round(100 * row[1] / row[0], 1) if row[0] else None})
        for aid, n, r in tconn.execute('SELECT account_id,COUNT(*),COALESCE(SUM(status=429),0) FROM log_events WHERE '
                                       + base + ' GROUP BY 1', (lo, hi, HISTORY_PATH)):
            per_acct[aid][0] += n
            per_acct[aid][1] += r
        row = tconn.execute('SELECT COALESCE(SUM(status=200),0),COALESCE(SUM(status=403),0) FROM log_events WHERE '
                            + base, (lo, hi, DOWNLOAD_PATH)).fetchone()
        tot = row[0] + row[1]
        dl.append({'day': label, 'ok': row[0], 'denied': row[1],
                   'denied_pct': round(100 * row[1] / tot, 1) if tot else None})
        for method, path, n in tconn.execute(
                "SELECT method,path,COUNT(*) FROM log_events WHERE category='ingress' AND event='http.response' "
                "AND at>=? AND at<? AND status=403 AND detail LIKE '%capability_denied%' GROUP BY 1,2", (lo, hi)):
            denied[(method, path)] += n
    accounts = sorted(({'account': aid[-6:], 'total': v[0], 'r429': v[1],
                        'r429_pct': round(100 * v[1] / v[0], 1) if v[0] else None}
                       for aid, v in per_acct.items() if aid), key=lambda x: -x['r429'])[:10]
    return {'history_429_by_day': hist, 'history_429_by_account': accounts, 'download_403_by_day': dl,
            'capability_denied_top': [{'method': m, 'path': p, 'count': n} for (m, p), n in denied.most_common(10)]}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', required=True)
    ap.add_argument('--telemetry')
    ap.add_argument('--days', type=int, default=7)
    ap.add_argument('--tz', default='Asia/Shanghai')
    ap.add_argument('--now', type=int)
    args = ap.parse_args(argv)
    now = args.now or int(time.time())
    tz = ZoneInfo(args.tz)
    days = day_bounds(tz, args.days, now)
    started = time.time()
    conn = ro(args.db)
    result = {'generated_at': datetime.fromtimestamp(now, tz).isoformat(), 'timezone': args.tz,
              'coverage': {'from': days[0][2], 'to': days[-1][2], 'last_day_partial': True},
              'revisit_moves': revisit_moves(conn, days), 'leases_on_unhealthy': leases_on_unhealthy(conn, days),
              'health_freshness': health_freshness(conn, now)}
    if args.telemetry:
        tconn = ro(args.telemetry)
        result.update(telemetry_metrics(tconn, days))
    result['elapsed_seconds'] = round(time.time() - started, 1)
    json.dump(result, sys.stdout, ensure_ascii=False, indent=1)
    sys.stdout.write('\n')


if __name__ == '__main__':
    main()
