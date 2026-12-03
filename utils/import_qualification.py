"""Durable import batches; probes share the credential-maintenance lease."""
from __future__ import annotations

from contextlib import closing
import asyncio
import json
import secrets
import time

from utils import credential_maintenance as maintenance, fleet_health, store

MAX_ITEMS = 20
MAX_SECONDS = 60
CONCURRENCY = 8
MAX_ATTEMPTS = 3
ITEM_TIMEOUT = 55


def migrate(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS import_batches (
        batch_id TEXT PRIMARY KEY, created_at INTEGER NOT NULL, public_json TEXT NOT NULL)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS import_qualification_items (
        batch_id TEXT NOT NULL, item_index INTEGER NOT NULL, account_id TEXT NOT NULL,
        credential_version INTEGER NOT NULL, expected_json TEXT NOT NULL,
        state TEXT NOT NULL, reason TEXT NOT NULL, checked_at INTEGER NOT NULL DEFAULT 0,
        next_retry_at INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
        owner TEXT NOT NULL DEFAULT '', lease_until INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(batch_id,item_index))''')


def enqueue(conn, batch_id, parsed, public, now):
    """Called inside the inventory import transaction; no external I/O."""
    migrate(conn)
    conn.execute('INSERT INTO import_batches VALUES(?,?,?)', (batch_id, now, json.dumps(public)))
    for index, item in enumerate(parsed['items']):
        if item['action'] not in ('created', 'updated'):
            continue
        row = item['_qualification_identity']
        conn.execute('''INSERT INTO import_qualification_items
            (batch_id,item_index,account_id,credential_version,expected_json,state,reason)
            VALUES(?,?,?,?,?,'pending','verification_pending')''',
            (batch_id, index, *row, json.dumps({'account_id': item.get('_account_id'),
                                              'user_id': item.get('_user_id')})))


def batch_report(batch_id):
    with closing(store._connect()) as conn:
        migrate(conn)
        batch = conn.execute('SELECT public_json FROM import_batches WHERE batch_id=?', (batch_id,)).fetchone()
        if batch is None:
            return None
        body = json.loads(batch[0])
        states = []
        for index, state, reason, checked, account_id in conn.execute(
            'SELECT item_index,state,reason,checked_at,account_id FROM import_qualification_items WHERE batch_id=?',
            (batch_id,)):
            body['items'][index]['qualification'] = dict(state=state, reason=reason, checked_at=checked)
            body['items'][index]['account_id'] = account_id
            states.append(state)
        body.update(batch_id=batch_id, completed=sum(s in ('qualified', 'rejected', 'superseded') for s in states),
                    qualification_total=len(states), pending=any(s in ('pending', 'running', 'retry_wait') for s in states))
        return body


def recent_batches():
    with closing(store._connect()) as conn:
        migrate(conn)
        return [{'batch_id': row[0], 'created_at': row[1]} for row in conn.execute(
            'SELECT batch_id,created_at FROM import_batches ORDER BY created_at DESC,rowid DESC LIMIT 20')]


def requires_qualification(token):
    """Generic health recovery cannot bypass an unadmitted import's proof."""
    with closing(store._connect()) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='import_qualification_items'").fetchone():
            return False
        row = conn.execute('''SELECT q.state FROM import_qualification_items q
            JOIN accounts a ON a.account_id=q.account_id WHERE a.token=?
            ORDER BY q.rowid DESC LIMIT 1''', (token,)).fetchone()
        return bool(row and row[0] != 'qualified')


def _claim(now, high_water):
    with maintenance._transaction() as conn:
        migrate(conn)
        row = conn.execute('''SELECT batch_id,item_index,account_id,credential_version,expected_json
            FROM import_qualification_items WHERE
            rowid<=? AND ((state IN ('pending','retry_wait') AND next_retry_at<=?) OR (state='running' AND lease_until<=?))
            ORDER BY checked_at,batch_id,item_index LIMIT 1''', (high_water, now, now)).fetchone()
        if row is None:
            return None
        owner = secrets.token_hex(16)
        conn.execute("UPDATE import_qualification_items SET state='running',owner=?,lease_until=?,attempts=attempts+1 "
                     'WHERE batch_id=? AND item_index=?', (owner, now + maintenance.LEASE_SECONDS, row[0], row[1]))
        return (*row, owner)


def _finish(job, result, now, version=None, token=None):
    batch_id, index, aid, original_version, _, owner = job
    with maintenance._transaction() as conn:
        claim = conn.execute('SELECT owner,attempts FROM import_qualification_items WHERE batch_id=? AND item_index=?',
                             (batch_id, index)).fetchone()
        if claim is None or claim[0] != owner:
            return
        if result['state'] == 'retry_wait' and (claim[1] >= MAX_ATTEMPTS or result['reason'] in
                ('unauthorized', 'forbidden', 'auth_failed', 'session_unauthenticated')):
            result = {**result, 'state': 'rejected'}
        current = conn.execute('SELECT credential_version,token,status FROM accounts WHERE account_id=?', (aid,)).fetchone()
        expected_version = original_version if version is None else version
        if current is None or current[0] != expected_version or token is not None and current[1] != token:
            result = {'state': 'superseded', 'reason': 'credential_changed'}
        elif current[2] == 'disabled':
            result = {'state': 'rejected', 'reason': 'account_disabled'}
        elif result['state'] == 'qualified':
            row = conn.execute('SELECT payload FROM account_probe_dimensions WHERE token=?', (current[1],)).fetchone()
            payload = json.loads(row[0]) if row else {}
            payload.setdefault('dimensions', {}).update(result['dimensions'])
            payload['dimensions'].pop('memory_policy', None)
            payload['checked_at'] = now
            payload['credential_version'] = expected_version
            conn.execute('INSERT INTO account_probe_dimensions(token,payload,checked_at) VALUES(?,?,?) '
                         'ON CONFLICT(token) DO UPDATE SET payload=excluded.payload,checked_at=excluded.checked_at',
                         (current[1], json.dumps(payload), now))
            conn.execute("UPDATE accounts SET status='healthy',plan_type=?,last_health_check=?,updated_at=? WHERE account_id=?",
                         (result['tier'], now, now, aid))
        elif result['state'] == 'rejected':
            conn.execute("UPDATE accounts SET status='unhealthy',updated_at=? WHERE account_id=?", (now, aid))
            from utils.pool_health_evidence import remember, reason
            remember(conn, aid, [reason('qualification', result['reason'], now, expected_version)])
        state = result['state']
        conn.execute('''UPDATE import_qualification_items SET state=?,reason=?,checked_at=?,next_retry_at=?,
            owner='',lease_until=0 WHERE batch_id=? AND item_index=?''',
            (state, result['reason'], now, now + 60 if state == 'retry_wait' else 0, batch_id, index))


async def _run_item(job, now):
    _, _, aid, version, expected, _ = job
    row = store.get_account_snapshot(account_id=aid)
    if row is not None and row['credential_version'] != version:
        # Renewal may have committed before a crashed qualification worker could
        # publish its verdict. Re-probe the current generation, never reuse proof.
        # A newer import already has its own job and supersedes this one instead.
        with maintenance._transaction() as conn:
            later = conn.execute('''SELECT 1 FROM import_qualification_items WHERE account_id=?
                AND rowid>(SELECT rowid FROM import_qualification_items WHERE batch_id=? AND item_index=?)''',
                (aid, job[0], job[1])).fetchone()
            attempts = conn.execute('SELECT attempts FROM import_qualification_items WHERE batch_id=? AND item_index=?', job[:2]).fetchone()[0]
            if later is None and attempts < MAX_ATTEMPTS:
                conn.execute('''UPDATE import_qualification_items SET credential_version=?,state='retry_wait',
                    reason='credential_recheck',owner='',lease_until=0,next_retry_at=?,checked_at=?
                    WHERE batch_id=? AND item_index=? AND owner=?''',
                    (row['credential_version'], now + 60, now, job[0], job[1], job[5]))
                return
        if later is None:
            _finish(job, {'state': 'rejected', 'reason': 'credential_busy'}, now,
                    version=row['credential_version'])
            return
    if row is None or row['credential_version'] != version:
        _finish(job, {'state': 'superseded', 'reason': 'credential_changed'}, now)
        return
    lease = None
    try:
        bundle = maintenance.bundle_for(row)
        if not bundle.get('session_token'):
            _finish(job, {'state': 'rejected', 'reason': 'web_session_missing'}, now)
            return
        channel = maintenance._channel(maintenance.metadata(row), 'st', version, bundle)
        if channel.get('state') in maintenance.STOP_STATES:
            _finish(job, {'state': 'rejected', 'reason': 'credential_reauthentication_required'}, now)
            return
        lease = maintenance.acquire(row['token'], 'st', now=now)
        if lease is None:
            raise maintenance.MaintenanceUnavailable('Credential operation pending')
        if lease.version != version:
            _finish(job, {'state': 'superseded', 'reason': 'credential_changed'}, now)
            return
        result = await fleet_health.qualify_import(lease, json.loads(expected))
        if result['state'] == 'qualified':
            row = maintenance.succeed(lease, result.pop('patch'), now=now)
            _finish(job, result, now, row['credential_version'], row['token'])
            current = store.get_account_snapshot(account_id=aid)
            if current and current['credential_version'] == row['credential_version'] and current['status'] == 'healthy':
                from utils import globals
                globals.clear_error_token(row['token'])
        else:
            _finish(job, result, now)
    except asyncio.CancelledError:
        raise
    except maintenance.MaintenanceUnavailable:
        _finish(job, {'state': 'retry_wait', 'reason': 'credential_busy'}, now)
    except Exception as exc:
        from utils.Logger import logger
        logger.warning(f'[import] qualification failed type={type(exc).__name__}')
        _finish(job, {'state': 'retry_wait', 'reason': 'qualification_unavailable'}, now)
    finally:
        if lease is not None:
            with maintenance._transaction() as conn:
                conn.execute('DELETE FROM credential_leases WHERE account_id=? AND owner=?', (aid, lease.owner))


async def run_pending_imports(now=None):
    """One bounded pass. Crashed owners expire; one bad item cannot stop a batch."""
    now = int(time.time()) if now is None else int(now)
    started, checked = time.monotonic(), 0
    with closing(store._connect()) as conn:
        migrate(conn)
        high_water = conn.execute('SELECT COALESCE(MAX(rowid),0) FROM import_qualification_items').fetchone()[0]
    async def worker():
        nonlocal checked
        while time.monotonic() - started < MAX_SECONDS:
            job = _claim(now, high_water)
            if job is None:
                return
            try:
                await asyncio.wait_for(_run_item(job, now), timeout=ITEM_TIMEOUT)
            except asyncio.TimeoutError:
                _finish(job, {'state': 'retry_wait', 'reason': 'timeout'}, now)
            except (store.StoreError, maintenance.MaintenanceUnavailable):
                # A database outage cannot be converted into a false verdict.
                # Its durable claim is recovered after the lease expires.
                return
            checked += 1
    await asyncio.gather(*(worker() for _ in range(CONCURRENCY)))
    return {'checked': checked}


async def recheck_account(account_id):
    """Explicit operator retry of the latest unsuccessful admission, under its lease."""
    now = int(time.time())
    with maintenance._transaction() as conn:
        migrate(conn)
        row = conn.execute('''SELECT batch_id,item_index,state,lease_until,expected_json
            FROM import_qualification_items WHERE account_id=? ORDER BY rowid DESC LIMIT 1''',
            (account_id,)).fetchone()
        if row is None or row[2] == 'qualified':
            return None
        if row[2] == 'running' and row[3] > now:
            return {'state': 'running', 'reason': 'credential_busy'}
        account = conn.execute('SELECT credential_version FROM accounts WHERE account_id=?',
                               (account_id,)).fetchone()
        if account is None:
            return {'state': 'rejected', 'reason': 'credential_changed'}
        owner = secrets.token_hex(16)
        conn.execute('''UPDATE import_qualification_items SET state='running',owner=?,lease_until=?,
            credential_version=?,attempts=?,next_retry_at=0 WHERE batch_id=? AND item_index=?''',
            (owner, now + maintenance.LEASE_SECONDS, account[0], MAX_ATTEMPTS, row[0], row[1]))
        job = (row[0], row[1], account_id, account[0], row[4], owner)
    try:
        await asyncio.wait_for(_run_item(job, now), timeout=ITEM_TIMEOUT)
    except asyncio.TimeoutError:
        _finish(job, {'state': 'rejected', 'reason': 'timeout'}, now)
    return batch_report(row[0])['items'][row[1]]['qualification']
