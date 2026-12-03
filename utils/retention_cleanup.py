"""Best-effort cleanup of explicitly indexed, ended formal seat generations.

The queue shares the fleet transaction. It never changes capacity, account
health, financial records or admin notifications. Unknown resources stay put.
"""
from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from urllib.parse import quote

from utils import store

MAX_ATTEMPTS = 3
LEASE_SECONDS = 60


def migrate(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS retention_resources (
        resource_id TEXT PRIMARY KEY, owner TEXT NOT NULL, account_id TEXT NOT NULL,
        entitlement_id TEXT NOT NULL, generation INTEGER NOT NULL)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS retention_jobs (
        job_id TEXT PRIMARY KEY, entitlement_id TEXT NOT NULL, generation INTEGER NOT NULL,
        owner TEXT NOT NULL, account_id TEXT NOT NULL, created_at INTEGER NOT NULL,
        UNIQUE(entitlement_id,generation))''')
    conn.execute('''CREATE TABLE IF NOT EXISTS retention_results (
        job_id TEXT NOT NULL, resource_id TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '',
        next_at INTEGER NOT NULL DEFAULT 0, lease TEXT NOT NULL DEFAULT '',
        lease_until INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(job_id,resource_id))''')


def may_register(conn, resource_id):
    """A durable deletion claim cannot be adopted by a newer request."""
    migrate(conn)
    return not conn.execute("SELECT 1 FROM retention_results WHERE resource_id=? AND state='running'",
                            (resource_id,)).fetchone()


def register_conversation(conn, context, resource_id):
    if context.is_trial or context.is_free or context.is_promotion or getattr(context, 'is_continuation', False):
        return
    migrate(conn)
    conn.execute('''INSERT INTO retention_resources VALUES (?,?,?,?,?)
        ON CONFLICT(resource_id) DO UPDATE SET generation=excluded.generation
        WHERE retention_resources.owner=excluded.owner
          AND retention_resources.account_id=excluded.account_id
          AND retention_resources.entitlement_id=excluded.entitlement_id
          AND retention_resources.generation<=excluded.generation''',
        (resource_id, context.owner, context.account_id, context.entitlement_id, context.generation))
    # A stream admitted before expiry can publish its ID after release. Its
    # durable registration must join the already-enqueued ended generation.
    conn.execute('''INSERT OR IGNORE INTO retention_results(job_id,resource_id)
        SELECT job_id,? FROM retention_jobs WHERE entitlement_id=? AND generation=?
        AND owner=? AND account_id=?''',
        (resource_id, context.entitlement_id, context.generation, context.owner, context.account_id))


def enqueue(conn, seat, now):
    """Called while releasing the Seat, on the caller's real write transaction."""
    if not conn.in_transaction:
        raise RuntimeError('Cleanup enqueue requires seat transaction')
    migrate(conn)
    row = conn.execute('SELECT user_id FROM user_entitlements WHERE entitlement_id=?',
                       (seat.entitlement_id,)).fetchone()
    if row is None:
        return
    owner = 'chat:' + hashlib.sha256((row[0] + ':' + seat.entitlement_id).encode()).hexdigest()
    conn.execute('INSERT OR IGNORE INTO retention_jobs VALUES (?,?,?,?,?,?)',
                 (uuid.uuid4().hex, seat.entitlement_id, seat.generation, owner, seat.account_id, now))
    job_id = conn.execute('SELECT job_id FROM retention_jobs WHERE entitlement_id=? AND generation=?',
                         (seat.entitlement_id, seat.generation)).fetchone()[0]
    conn.execute('''INSERT OR IGNORE INTO retention_results(job_id,resource_id)
        SELECT ?,resource_id FROM retention_resources WHERE owner=? AND account_id=?
        AND entitlement_id=? AND generation=?''',
        (job_id, owner, seat.account_id, seat.entitlement_id, seat.generation))


def get_job(entitlement_id, generation):
    with store._connect() as conn:
        migrate(conn)
        cursor = conn.execute('SELECT * FROM retention_jobs WHERE entitlement_id=? AND generation=?',
                              (entitlement_id, generation))
        row = cursor.fetchone()
        return dict(zip((col[0] for col in cursor.description), row)) if row else None


def list_results(job_id):
    with store._connect() as conn:
        migrate(conn)
        cursor = conn.execute('SELECT resource_id,state,attempts,reason FROM retention_results '
                              'WHERE job_id=? ORDER BY resource_id', (job_id,))
        names = [col[0] for col in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]


def _eligible(conn, job, resource_id):
    eid, generation, owner, account = job
    resource = conn.execute('SELECT owner,account_id,entitlement_id,generation '
                            'FROM retention_resources WHERE resource_id=?', (resource_id,)).fetchone()
    conversation = conn.execute('SELECT seed,account FROM conversations WHERE conv_id=?',
                                (resource_id,)).fetchone()
    if resource != (owner, account, eid, generation) or conversation != (owner, account):
        return 'ownership_changed'
    seat = conn.execute('SELECT account_id,generation,released FROM entitlement_seats '
                        'WHERE entitlement_id=?', (eid,)).fetchone()
    # Re-purchase on the same account preserves its history, even before a new
    # generation has explicitly re-saved each individual conversation.
    if seat and not seat[2] and seat[0] == account and seat[1] >= generation:
        return 'active_generation'
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='experience_tasks'").fetchone():
        if conn.execute('SELECT 1 FROM experience_tasks WHERE account_id=? AND conversation_id=? '
                        'AND depends_on_account=1', (account, resource_id)).fetchone():
            return 'execution_inflight'
    return None


def _claim(job_id, resource_id, now):
    with store._connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute('SELECT state,attempts,next_at,lease_until FROM retention_results '
                           'WHERE job_id=? AND resource_id=?', (job_id, resource_id)).fetchone()
        if not row or row[0] in ('deleted', 'absent', 'skipped') or row[2] > now:
            return None
        if row[0] == 'running' and row[3] > now:
            return None
        if row[1] >= MAX_ATTEMPTS:
            conn.execute("UPDATE retention_results SET state='failed',reason='attempt_limit',lease='' "
                         'WHERE job_id=? AND resource_id=?', (job_id, resource_id))
            return None
        job = conn.execute('SELECT entitlement_id,generation,owner,account_id '
                           'FROM retention_jobs WHERE job_id=?', (job_id,)).fetchone()
        reason = _eligible(conn, job, resource_id)
        if reason:
            conn.execute("UPDATE retention_results SET state='skipped',reason=?,lease='' "
                         'WHERE job_id=? AND resource_id=?', (reason, job_id, resource_id))
            return None
        lease = uuid.uuid4().hex
        conn.execute("UPDATE retention_results SET state='running',attempts=attempts+1,lease=?,"
                     "lease_until=?,reason='' WHERE job_id=? AND resource_id=?",
                     (lease, now + LEASE_SECONDS, job_id, resource_id))
        return job, lease


def _finish(job_id, resource_id, job, lease, status, now):
    state = 'deleted' if status == 200 else 'absent' if status == 404 else 'failed'
    reason = '' if state != 'failed' else 'upstream_unavailable'
    with store._connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        result = conn.execute('UPDATE retention_results SET state=?,reason=?,lease=?,next_at=? '
                              'WHERE job_id=? AND resource_id=? AND lease=?',
                              (state, reason, '', now + 300, job_id, resource_id, lease))
        if result.rowcount and state in ('deleted', 'absent'):
            # Keep a local tombstone: a late response must not resurrect history.
            conn.execute('UPDATE conversations SET is_visible=0 WHERE conv_id=? AND seed=? AND account=?',
                         (resource_id, job[2], job[3]))


def _due_owners(now):
    # Existing seed expiry only reconciles legacy bindings. Formal seats must
    # also expire when the customer never returns to the Dashboard.
    with store._connect() as conn:
        cursor = conn.execute("SELECT value FROM meta WHERE key='retention_scan_cursor'").fetchone()
        rows = conn.execute('''SELECT DISTINCT a.email FROM entitlement_seats s
            JOIN user_entitlements e ON e.entitlement_id=s.entitlement_id
            JOIN user_auth a ON a.user_id=e.user_id
            JOIN orders o ON o.order_id=s.source_order_id
            WHERE s.released=0 AND o.expires_at<=?
            ORDER BY (a.email<=?),a.email LIMIT 50''', (now, cursor[0] if cursor else '')).fetchall()
        return [row[0] for row in rows]


def _reconcile_owner(email, now):
    from utils.entitlement_store import sync_user_entitlements
    try:
        # Re-read paid renewals *after* obtaining the actual writer lock.
        sync_user_entitlements(email, now)
    finally:
        with store._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('retention_scan_cursor',?)", (email,))


async def run_pending(now=None):
    """Reconcile <=50 owners and delete <=50 resources within a 45s budget."""
    deadline = time.monotonic() + 45
    ts = int(time.time()) if now is None else now
    for email in await asyncio.to_thread(_due_owners, ts):
        if time.monotonic() >= deadline:
            break
        try:
            await asyncio.to_thread(_reconcile_owner, email, ts)
        except Exception:
            from utils.Logger import logger
            logger.warning('[retention_cleanup] formal expiry reconciliation unavailable')
    with store._connect() as conn:
        migrate(conn)
        rows = conn.execute("SELECT job_id,resource_id FROM retention_results WHERE state IN "
                            "('pending','failed','running') AND attempts<? AND next_at<=? "
                            'ORDER BY next_at,job_id,resource_id LIMIT 50', (MAX_ATTEMPTS, ts)).fetchall()
        # A process can die after its last submission. Do not leave a permanent
        # claim that would prevent later saves; the third attempt stays final.
        conn.execute("UPDATE retention_results SET state='failed',reason='attempt_limit',lease='' "
                     "WHERE state='running' AND attempts>=? AND lease_until<=?", (MAX_ATTEMPTS, ts))
    for job_id, resource_id in rows:
        if time.monotonic() >= deadline:
            break
        claim = _claim(job_id, resource_id, ts)
        if claim is None:
            continue
        job, lease = claim
        status = None
        try:
            status = await asyncio.wait_for(delete_resource(job[3], 'conversation', resource_id),
                                            min(15, max(.01, deadline - time.monotonic())))
        except Exception:
            # Never persist/log transport exception strings (may contain cookies).
            pass
        finally:
            _finish(job_id, resource_id, job, lease, status, ts)


async def delete_resource(account_id, kind, resource_id):
    """ChatGPT single-conversation soft deletion; never account-wide or files.

    Resolve the *current* account credential and normal proxy/fingerprint at
    execution time. This uses the same PATCH as the authenticated Chat UI.
    """
    if kind != 'conversation' or not resource_id:
        raise ValueError('Unsupported cleanup resource')
    from chatgpt.fp import extract_header_fp, get_fp
    from gateway.frontend_sync import get_session_cookie
    from utils.credential_maintenance import bundle_for, expiry
    from utils.Client import Client
    from utils.configs import pick_chatgpt_base_url

    account = store.get_account_snapshot(account_id=account_id)
    if not account or account['status'] != 'healthy':
        raise ValueError('Cleanup account unavailable')
    token = account['token']
    # Maintenance owns refresh and account health. A nonessential cleanup must
    # not trigger renew() and demote supply as a side effect of refresh failure.
    bundle = bundle_for(account)
    access = bundle.get('access_token')
    expires_at = expiry(bundle)
    if not access or expires_at and expires_at <= time.time():
        raise ValueError('Cleanup credential unavailable')
    fp = get_fp(token).copy()
    client = Client(proxy=fp.pop('proxy_url', None), impersonate=fp.pop('impersonate', 'safari15_3'), timeout=15)
    try:
        headers = extract_header_fp(fp)
        headers.update({'authorization': 'Bearer ' + access, 'origin': 'https://chatgpt.com'})
        response = await client.request('PATCH', pick_chatgpt_base_url().rstrip('/') +
            '/backend-api/conversation/' + quote(resource_id, safe=''),
            headers=headers, cookies=get_session_cookie(token, access), json={'is_visible': False})
        return response.status_code
    finally:
        await client.close()
