"""Read-only order filters shared by the wallet, owner API and audited export.

Time windows refer to order creation, with an inclusive start and exclusive end.
Payment time is exposed only through verified_paid_at, never mutable updated_at.
"""
from dataclasses import dataclass
from datetime import datetime
import csv
import io

from utils import store

STATUSES = {'pending': '待支付', 'paid': '已支付', 'failed': '失败',
            'expired': '已过期', 'refunding': '退款处理中', 'refunded': '已退款'}
FIELDS = ('order_id', 'tier_id', 'amount', 'currency', 'status', 'created_at',
          'expires_at', 'verified_paid_at')


@dataclass(frozen=True)
class OrderFilters:
    status: str = ''
    order_id: str = ''
    since: int | None = None
    until: int | None = None
    q: str = ''

    def __post_init__(self):
        if self.status and self.status not in STATUSES:
            raise ValueError('Invalid order status')
        if not isinstance(self.order_id, str) or len(self.order_id) > 512:
            raise ValueError('Invalid order ID')
        if not isinstance(self.q, str) or len(self.q) > 512:
            raise ValueError('Invalid order keyword')
        for stamp in (self.since, self.until):
            if stamp is not None and (type(stamp) is not int or not 0 <= stamp <= 253402300799):
                raise ValueError('Invalid order timestamp')
        if self.since is not None and self.until is not None and self.until < self.since:
            raise ValueError('Reversed order window')

    @classmethod
    def from_query(cls, query):
        def stamp(key):
            value = query.get(key, '')
            if not value:
                return None
            if len(value) == 10 and value[4] == '-' and value[7] == '-':
                return int(datetime.strptime(value, '%Y-%m-%d').timestamp())
            return int(value)
        try:
            return cls(query.get('status', ''), query.get('order_id', ''), stamp('since'), stamp('until'),
                       query.get('q', ''))
        except (TypeError, ValueError, OverflowError, OSError):
            raise ValueError('Invalid order filters') from None


def order_matches_keyword(order, query):
    """Shared list/export search over source order, owner email and product ID."""
    needle = query.strip().casefold()
    return not needle or needle in ' '.join(
        str(order.get(field) or '') for field in ('order_id', 'email', 'tier_id')).casefold()


def orders(*, email, filters=None):
    """email=None requires administrator authorization in the calling route."""
    filters = filters or OrderFilters()
    rows = store.list_orders(email=email, strict=True)
    return [row for row in rows
            if order_matches_keyword(row, filters.q)
            and (not filters.order_id or row.get('order_id') == filters.order_id)
            and (not filters.status or row.get('status') == filters.status)
            and (filters.since is None or row.get('created_at') is not None and row['created_at'] >= filters.since)
            and (filters.until is None or row.get('created_at') is not None and row['created_at'] < filters.until)]


def public_orders(rows):
    return [{field: row.get(field) for field in FIELDS} for row in rows]


def order_csv(rows):
    output = io.StringIO(newline='')
    writer = csv.DictWriter(output, fieldnames=FIELDS, extrasaction='ignore')
    writer.writeheader()
    for row in rows:
        values = {}
        for field in FIELDS:
            value = '' if row.get(field) is None else str(row[field])
            values[field] = "'" + value if value.lstrip().startswith(('=', '+', '-', '@')) else value
        writer.writerow(values)
    return '\ufeff' + output.getvalue()


def funnel(*, since, until):
    """Independent per-user first-event counts in [since,until), not a cohort.

    Incomplete historical stage evidence is excluded from that stage rather
    than calling a later known event the first. Unknowns are reported across
    history, since their missing times cannot be assigned to any window.
    This is a read-only projection of existing ledgers, never an event writer.
    """
    from contextlib import closing
    import sqlite3
    OrderFilters(since=since, until=until)
    if since is None or until is None:
        raise ValueError('Explicit time window required')
    try:
        with closing(store._connect()) as conn:
            conn.execute('BEGIN')  # Every stage reads one consistent snapshot.
            registered = conn.execute('''SELECT COUNT(*) FROM (
                SELECT user_id,MIN(created_at) AS first_at FROM user_auth GROUP BY user_id
                ) WHERE first_at>=? AND first_at<?''', (since, until)).fetchone()[0]
            counts = {'registered': registered}
            legacy_trial_users = {row[0] for row in conn.execute('''SELECT a.user_id
                FROM trial_grants g JOIN user_auth a ON a.email=g.email AND a.seed=g.seed
                WHERE g.used > (SELECT COUNT(*) FROM experience_tasks t
                    WHERE t.email=g.email AND t.seed=g.seed AND t.settlement='settled')''')}
            unknown = conn.execute('SELECT 1 FROM user_auth WHERE created_at IS NULL LIMIT 1').fetchone() is not None
            for stage, field, evidence in (
                ('trial_started', 'submitted_at', 't.submission_count=1'),
                ('trial_succeeded', 'delivered_at', "t.settlement='settled'"),
            ):
                # Field and evidence are fixed code enums, never caller input.
                rows = conn.execute('SELECT a.user_id,MIN(t.' + field + '),'
                    'SUM(CASE WHEN t.' + field + ' IS NULL THEN 1 ELSE 0 END) '
                    'FROM experience_tasks t JOIN user_auth a ON a.email=t.email AND a.seed=t.seed '
                    'WHERE ' + evidence + ' GROUP BY a.user_id').fetchall()
                counts[stage] = sum(uid not in legacy_trial_users and missing == 0
                                    and first is not None and since <= first < until
                                    for uid, first, missing in rows)
                unknown = unknown or any(missing for _, _, missing in rows)
            # All verified receipts, including later-refunded purchases, retain
            # their payment fact. Legacy status-only purchases have unknown dates.
            rows = conn.execute('''SELECT a.user_id,
                MIN(CASE WHEN r.payment_status='verified' AND r.paid_at>0
                    AND r.paid_at=o.verified_paid_at THEN r.paid_at END),
                SUM(CASE WHEN r.payment_status='verified' AND r.paid_at>0
                    AND r.paid_at=o.verified_paid_at THEN 0 ELSE 1 END)
                FROM orders o JOIN user_auth a ON a.email=o.email
                LEFT JOIN payment_receipts r ON r.order_id=o.order_id
                WHERE r.order_id IS NOT NULL OR o.status IN ('paid','refunding','refunded')
                GROUP BY a.user_id''').fetchall()
            counts['first_paid'] = sum(missing == 0 and first is not None and since <= first < until
                                       for _, first, missing in rows)
            unknown = unknown or any(missing for _, _, missing in rows)
            unknown = unknown or bool(legacy_trial_users)
        return {'window': {'since': since, 'until': until, 'basis': 'first_event'},
                'counts': counts, 'unknown_history': bool(unknown)}
    except sqlite3.Error as exc:
        raise store.StoreError('First-event statistics unavailable') from exc
