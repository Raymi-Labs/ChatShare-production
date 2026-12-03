#!/usr/bin/env python3
"""Offline replay: old vs new public account ordering on real entry events (T2).

Read-only. For every lease created in the window it reconstructs, at that
instant, the candidate set (accounts that received any lease within +-30 min
and were below the 3-seat cap) and the visitor's familiar accounts (content
or completed task before the lease). It then asks both orderings which account
they would choose and reports:

* revisit move rate (visitor had same-tier familiar content but landed elsewhere)
* per-account load concentration: max/mean of leases assigned per 5-minute bucket

Upstream traffic is not reconstructible, so both orderings break ties by
occupancy only; that makes the comparison about the *affinity rule*, not the
traffic term. Coverage and approximations are printed with the result.

usage: replay_affinity.py --db public.sqlite3 --from 2026-10-31 --to 2026-11-03
"""
import argparse
import bisect
import collections
import json
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

SEATS = 3
TZ = ZoneInfo('Asia/Shanghai')


def ro(path):
    c = sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=30)
    c.execute('PRAGMA query_only=1')
    return c


def old_choice(cands, occ, hist):
    """v3.4.41: familiar only if occupancy <= minimum + 1."""
    minimum = min(occ.get(a, 0) for a in cands)
    familiar = [a for a in cands if a in hist and occ.get(a, 0) <= minimum + 1]
    if familiar:
        return min(familiar, key=lambda a: (-hist[a], occ.get(a, 0), a))
    return min(cands, key=lambda a: (occ.get(a, 0), a))


def new_choice(cands, occ, hist):
    """feature/feedback-fixes: any familiar account with a free seat first."""
    return min(cands, key=lambda a: (a not in hist, -hist.get(a, 0), occ.get(a, 0), a))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', required=True)
    ap.add_argument('--from', dest='lo', required=True)
    ap.add_argument('--to', dest='hi', required=True)
    a = ap.parse_args(argv)
    lo = int(datetime.strptime(a.lo, '%Y-%m-%d').replace(tzinfo=TZ).timestamp())
    hi = int(datetime.strptime(a.hi, '%Y-%m-%d').replace(tzinfo=TZ).timestamp())
    c = ro(a.db)
    tier = dict(c.execute('SELECT account_id,tier FROM accounts'))
    leases = c.execute('SELECT visitor_hash,account_id,tier,created_at,COALESCE(released_at,9e18) FROM pb_leases '
                       'WHERE created_at<? ORDER BY created_at', (hi,)).fetchall()
    starts = collections.defaultdict(list)
    for _, aid, _, ca, _ in leases:
        starts[aid].append(ca)
    for v in starts.values():
        v.sort()
    familiar = collections.defaultdict(list)
    for vh, aid, at in c.execute('SELECT o.visitor_hash,p.account_id,p.created_at FROM pb_content p '
                                 'JOIN pb_owners o ON o.id=p.owner_id'):
        familiar[vh].append((at, aid))
    for vh, aid, at in c.execute("SELECT l.visitor_hash,l.account_id,t.finished_at FROM pb_tasks t JOIN pb_leases l "
                                 "USING(lease_id) WHERE t.state='completed' AND t.kind<>'upload' AND t.finished_at IS NOT NULL"):
        familiar[vh].append((at, aid))
    for v in familiar.values():
        v.sort()
    open_leases = collections.defaultdict(list)  # account -> list of (created, released)
    stats = {k: collections.Counter() for k in ('old', 'new', 'actual')}
    buckets = {k: collections.defaultdict(collections.Counter) for k in ('old', 'new', 'actual')}
    events = 0
    for vh, aid, tr, ca, ra in leases:
        if ca >= lo:
            def served(x):
                s = starts.get(x, [])
                i = bisect.bisect_left(s, ca - 1800)
                return i < len(s) and s[i] <= ca + 1800
            occ = {x: sum(1 for c0, r0 in open_leases[x] if c0 < ca <= r0) for x in tier}
            cands = [x for x in tier if tier[x] == tr and served(x) and occ[x] < SEATS]
            if aid not in cands:
                cands.append(aid)  # the real choice was by definition admissible
            hist = {}
            for at, x in familiar.get(vh, []):
                if at >= ca:
                    break
                if tier.get(x) == tr:
                    hist[x] = at
            choices = {'old': old_choice(cands, occ, hist), 'new': new_choice(cands, occ, hist), 'actual': aid}
            events += 1
            bucket = ca // 300
            for k, chosen in choices.items():
                buckets[k][bucket][chosen] += 1
                if hist:
                    stats[k]['revisits'] += 1
                    stats[k]['moved'] += chosen not in hist
        open_leases[aid].append((ca, ra))
    out = {'window': [a.lo, a.hi], 'lease_events': events,
           'approximation': 'candidates = accounts leased within +-30min below 3 seats; occupancy from lease intervals; '
                            'upstream traffic term not reconstructible (both orderings tie-break on occupancy)'}
    for k in ('actual', 'old', 'new'):
        s = stats[k]
        conc = []
        for counts in buckets[k].values():
            vals = list(counts.values())
            if len(vals) >= 2:
                conc.append(max(vals) / (sum(vals) / len(vals)))
        conc.sort()
        out[k] = {'revisits': s['revisits'], 'moved': s['moved'],
                  'moved_pct': round(100 * s['moved'] / s['revisits'], 1) if s['revisits'] else None,
                  'load_max_over_mean_p50': round(conc[len(conc) // 2], 2) if conc else None,
                  'load_max_over_mean_p90': round(conc[int(len(conc) * 0.9)], 2) if conc else None,
                  'buckets_with_2plus_accounts': len(conc)}
    print(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
