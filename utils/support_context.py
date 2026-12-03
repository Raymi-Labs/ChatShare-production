"""Read-only, owner-scoped support preview; no credentials or conversation content."""
from contextlib import closing
import re
import sqlite3
import time

from utils import store

_SAFE_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z')
_ORDER_STATES = frozenset(('pending', 'paid', 'failed', 'expired', 'refunding', 'refunded'))
_OUTCOMES = frozenset(('processing', 'success', 'failed', 'cancelled'))


def _safe_id(value):
    return isinstance(value, str) and _SAFE_ID.fullmatch(value) is not None


def _safe_time(value):
    return type(value) is int and 0 <= value <= 253402300799


def snapshot(email: str) -> dict:
    """Caller must authenticate email from a live website session, never a query.

    At most five recent rows per category are projected from one database
    snapshot. Malformed legacy identifiers/timestamps are omitted, unknown
    statuses are labelled unknown, and storage failures never become empty lists.
    """
    if not isinstance(email, str) or not email:
        raise ValueError('Owner required')
    try:
        with closing(store._connect()) as conn:
            conn.execute('BEGIN')
            owner = conn.execute('SELECT user_id,seed FROM user_auth WHERE email=?', (email,)).fetchone()
            if not owner or not _safe_id(owner[0]):
                raise store.StoreError('Support identity unavailable')
            orders = conn.execute('''SELECT order_id,created_at,status FROM orders WHERE email=?
                ORDER BY created_at DESC,order_id LIMIT 5''', (email,)).fetchall()
            requests = conn.execute('''SELECT request_id,occurred_at,outcome FROM (
                SELECT request_id,occurred_at,outcome FROM usage_details WHERE user_id=?
                UNION ALL
                SELECT attempt_id,created_at,
                    CASE WHEN settlement='settled' THEN 'success'
                         WHEN settlement='released' AND failure_reason='cancelled' THEN 'cancelled'
                         WHEN settlement='released' THEN 'failed' ELSE 'processing' END
                FROM experience_tasks WHERE email=? AND seed=?
                ) ORDER BY occurred_at DESC,request_id LIMIT 5''', (owner[0], email, owner[1])).fetchall()
        return {
            'user_id': owner[0], 'generated_at': int(time.time()),
            'orders': [{'order_id': oid, 'created_at': stamp,
                        'status': status if status in _ORDER_STATES else 'unknown'}
                       for oid, stamp, status in orders if _safe_id(oid) and _safe_time(stamp)],
            'requests': [{'request_id': rid, 'occurred_at': stamp,
                          'outcome': outcome if outcome in _OUTCOMES else 'unknown'}
                         for rid, stamp, outcome in requests if _safe_id(rid) and _safe_time(stamp)],
        }
    except sqlite3.Error as exc:
        raise store.StoreError('Support context unavailable') from exc
