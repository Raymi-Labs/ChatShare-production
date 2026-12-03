"""Durable trial execution and trusted delivery, sharing the existing quota ledger.

No network calls or browser authorization live here. Callers must verify upstream
observations and complete downstream transport before invoking delivery success.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
import secrets
import sqlite3
import time
from typing import Literal

from utils import store

Kind = Literal['chat', 'research']
Phase = Literal['admitted', 'submitting', 'running', 'unknown', 'upstream_completed',
                'delivery_ready', 'delivered', 'failed', 'delivery_expired']
Settlement = Literal['reserved', 'settled', 'released']
RESULT_SECONDS = 86400
MAX_RESULT_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class TaskSnapshot:
    attempt_id: str
    email: str
    seed: str
    account_id: str
    reservation_id: str
    kind: Kind
    phase: Phase
    settlement: Settlement
    submission_count: int
    conversation_id: str | None
    upstream_task_id: str | None
    tool_message_id: str | None
    result_body: str | None
    upstream_completed_at: int | None
    result_expires_at: int | None
    last_progress_at: int
    unknown_since: int | None
    execution_unknown: bool
    depends_on_account: bool
    failure_reason: str | None


def migrate(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS experience_tasks (
        attempt_id TEXT PRIMARY KEY, email TEXT NOT NULL, seed TEXT NOT NULL,
        account_id TEXT NOT NULL, reservation_id TEXT NOT NULL UNIQUE,
        kind TEXT NOT NULL CHECK(kind IN ('chat','research')),
        phase TEXT NOT NULL, settlement TEXT NOT NULL CHECK(settlement IN ('reserved','settled','released')),
        submission_count INTEGER NOT NULL DEFAULT 0 CHECK(submission_count IN (0,1)),
        conversation_id TEXT, upstream_task_id TEXT, result_body TEXT,
        upstream_completed_at INTEGER, result_expires_at INTEGER,
        last_progress_at INTEGER NOT NULL, unknown_since INTEGER,
        execution_unknown INTEGER NOT NULL DEFAULT 0,
        depends_on_account INTEGER NOT NULL DEFAULT 1, failure_reason TEXT,
        lease_token TEXT, lease_owner TEXT, lease_until INTEGER,
        created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
    )''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_experience_account ON experience_tasks(account_id,depends_on_account)')
    columns = {row[1] for row in conn.execute('PRAGMA table_info(experience_tasks)')}
    for name in ('tool_message_id', 'progress_marker'):
        if name not in columns:
            conn.execute('ALTER TABLE experience_tasks ADD COLUMN ' + name + ' TEXT')
    # Event times are written by the real transition only. Never infer old
    # submission/delivery dates from admission, progress, or scanner timestamps.
    for name in ('last_scan_at', 'submitted_at', 'delivered_at'):
        if name not in columns:
            conn.execute('ALTER TABLE experience_tasks ADD COLUMN ' + name + ' INTEGER')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_experience_parent ON experience_tasks(seed,conversation_id)')


@contextmanager
def _transaction():
    try:
        with store._WRITE_LOCK, closing(store._connect()) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('BEGIN IMMEDIATE')
            try:
                migrate(conn)
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
    except sqlite3.Error as exc:
        raise store.StoreError('Experience task storage unavailable') from exc


def _text(value, field, *, optional=False):
    if optional and value is None:
        return
    if not isinstance(value, str) or not value.strip() or len(value) > 512:
        raise ValueError('Invalid ' + field)


def _stamp(now):
    if now is None:
        return int(time.time())
    if type(now) is not int or now < 0:
        raise ValueError('Invalid timestamp')
    return now


def _get(conn, attempt_id):
    return conn.execute('SELECT * FROM experience_tasks WHERE attempt_id=?', (attempt_id,)).fetchone()


def _snapshot(row):
    if row is None:
        return None
    values = {name: row[name] for name in TaskSnapshot.__dataclass_fields__}
    for name in ('execution_unknown', 'depends_on_account'):
        values[name] = bool(values[name])
    return TaskSnapshot(**values)


def attach_attempt(attempt_id: str, *, email: str, seed: str, account_id: str,
                   reservation_id: str, kind: Kind, now: int | None = None,
                   chat_user_id: str | None = None) -> TaskSnapshot:
    from utils.seed_lifecycle import _account_occupancy
    for name, value in (('attempt', attempt_id), ('email', email), ('seed', seed),
                        ('account', account_id), ('reservation', reservation_id)):
        _text(value, name)
    if kind not in ('chat', 'research'):
        raise ValueError('Invalid task kind')
    ts = _stamp(now)
    with _transaction() as conn:
        existing = _get(conn, attempt_id)
        identity = (email, seed, account_id, reservation_id, kind)
        if existing:
            if tuple(existing[key] for key in ('email','seed','account_id','reservation_id','kind')) != identity:
                raise ValueError('Attempt identity conflict')
            return _snapshot(existing)
        reservation = conn.execute('SELECT email,seed,status FROM trial_reservations WHERE res_id=?',
                                   (reservation_id,)).fetchone()
        if reservation is None or tuple(reservation) != (email, seed, 'reserved'):
            raise ValueError('Reservation ownership mismatch')
        if chat_user_id is not None:
            # Host authorization selected a temporary mount, never a formal Seat
            # or legacy users.current_account. Recheck the trusted identity and
            # grant tier atomically with attaching its original execution account.
            bound = conn.execute("""SELECT a.account_id FROM user_auth u
                JOIN trial_grants g ON g.email=u.email AND g.seed=u.seed
                JOIN accounts a ON a.plan_type=g.tier
                WHERE u.email=? AND u.seed=? AND u.user_id=? AND u.status='active'
                  AND a.account_id=? AND a.status='healthy'""",
                (email, seed, chat_user_id, account_id)).fetchone()
        else:
            bound = conn.execute("""SELECT a.account_id FROM user_auth auth
                JOIN users u ON u.seed=auth.seed JOIN accounts a ON a.token=u.current_account
                WHERE auth.email=? AND auth.seed=? AND auth.status='active' """, (email, seed)).fetchone()
        if not bound or bound[0] != account_id:
            raise ValueError('Execution account mismatch')
        # Route selection and admission are separate requests. A solo checkout
        # may win between them; attaching must recheck inside this transaction.
        token = conn.execute('SELECT token FROM accounts WHERE account_id=?', (account_id,)).fetchone()[0]
        if chat_user_id is not None:
            from utils.seed_lifecycle import _candidate_denial
            tier = conn.execute('SELECT plan_type FROM accounts WHERE account_id=?', (account_id,)).fetchone()[0]
            if _candidate_denial(conn, token, tier, seed, 0, 'shared', ts, trial=True):
                raise ValueError('Trial execution account unavailable')
            if conn.execute("SELECT 1 FROM orders WHERE email=? AND status='paid' LIMIT 1", (email,)).fetchone():
                raise ValueError('Trial admission replaced by purchase')
        if _account_occupancy(conn, token, '', ts)[1]:
            raise ValueError('Execution account became exclusive')
        if conn.execute('SELECT 1 FROM experience_tasks WHERE reservation_id=?', (reservation_id,)).fetchone():
            raise ValueError('Reservation already attached')
        conn.execute('''INSERT INTO experience_tasks
            (attempt_id,email,seed,account_id,reservation_id,kind,phase,settlement,
             last_progress_at,created_at,updated_at) VALUES (?,?,?,?,?,?,'admitted','reserved',?,?,?)''',
                     (attempt_id, *identity, ts, ts, ts))
        # Transfer ownership from a worker PID to this durable task. Existing
        # orphan recovery deliberately ignores non-PID identifiers. Same atomic
        # transaction means a crash cannot detach quota from both owners.
        conn.execute('UPDATE trial_reservations SET instance_id=?,updated_at=? WHERE res_id=?',
                     ('task:' + attempt_id, ts, reservation_id))
        return _snapshot(_get(conn, attempt_id))


def get_task(attempt_id: str) -> TaskSnapshot | None:
    _text(attempt_id, 'attempt')
    with _transaction() as conn:
        return _snapshot(_get(conn, attempt_id))


def list_tasks(*, seed: str | None = None, conversation_id: str | None = None,
               pending: bool = False, limit: int = 100) -> list[TaskSnapshot]:
    where, values = [], []
    for field, value in (('seed', seed), ('conversation_id', conversation_id)):
        if value is not None:
            where.append(field + '=?')
            values.append(value)
    if pending:
        where.append("(settlement='reserved' OR depends_on_account=1 OR result_body IS NOT NULL)")
    with _transaction() as conn:
        order = 'COALESCE(last_scan_at,0),updated_at,attempt_id' if pending else 'updated_at,attempt_id'
        rows = conn.execute('SELECT * FROM experience_tasks' +
                            (' WHERE ' + ' AND '.join(where) if where else '') +
                            ' ORDER BY ' + order + ' LIMIT ?', (*values, limit)).fetchall()
        return [_snapshot(row) for row in rows]


def release_lease(attempt_id: str, lease: str, *, scanned_at: int | None = None) -> None:
    with _transaction() as conn:
        if scanned_at is not None:
            conn.execute('UPDATE experience_tasks SET last_scan_at=? WHERE attempt_id=? AND lease_token=?',
                         (_stamp(scanned_at), attempt_id, lease))
        conn.execute('UPDATE experience_tasks SET lease_until=NULL,lease_token=NULL,lease_owner=NULL '
                     'WHERE attempt_id=? AND lease_token=?', (attempt_id, lease))


def acquire_lease(attempt_id: str, *, owner: str, now: int | None = None, ttl: int = 60) -> str | None:
    _text(attempt_id, 'attempt')
    _text(owner, 'owner')
    ts = _stamp(now)
    if type(ttl) is not int or ttl <= 0:
        raise ValueError('Invalid lease duration')
    with _transaction() as conn:
        token = secrets.token_urlsafe(32)
        changed = conn.execute('''UPDATE experience_tasks SET lease_token=?,lease_owner=?,lease_until=?
            WHERE attempt_id=? AND (lease_until IS NULL OR lease_until<=?)''',
                               (token, owner, ts + ttl, attempt_id, ts)).rowcount
        return token if changed else None


def _leased(row, lease, ts):
    return bool(row and isinstance(lease, str) and row['lease_token'] == lease
                and row['lease_until'] > ts and ts >= row['updated_at'])


def record_submission(attempt_id: str, lease: str, *, now: int | None = None) -> bool:
    ts = _stamp(now)
    with _transaction() as conn:
        row = _get(conn, attempt_id)
        if not _leased(row, lease, ts) or row['settlement'] != 'reserved' or row['submission_count']:
            return False
        conn.execute("UPDATE experience_tasks SET submission_count=1,phase='submitting',submitted_at=COALESCE(submitted_at,?),updated_at=? WHERE attempt_id=?",
                     (ts, ts, attempt_id))
        return True


def observe(attempt_id: str, lease: str, *, status: str, now: int | None = None,
            conversation_id: str | None = None, upstream_task_id: str | None = None,
            tool_message_id: str | None = None, research: bool = False,
            progress_marker: str | None = None,
            result_body: str | None = None, result_id: str | None = None,
            upstream_result_url: str | None = None) -> bool:
    if status not in ('running', 'unknown', 'completed'):
        raise ValueError('Invalid upstream observation')
    for name, value in (('conversation', conversation_id), ('upstream task', upstream_task_id),
                        ('tool message', tool_message_id), ('progress marker', progress_marker),
                        ('result', result_id), ('result URL', upstream_result_url)):
        _text(value, name, optional=True)
    if result_body is not None and not isinstance(result_body, str):
        raise ValueError('Invalid text result')
    body = result_body if result_body and result_body.strip() and len(result_body.encode()) <= MAX_RESULT_BYTES else None
    ts = _stamp(now)
    with _transaction() as conn:
        row = _get(conn, attempt_id)
        if not _leased(row, lease, ts):
            return False
        if status == 'completed' and not row['submission_count']:
            return False
        for field, value in (('conversation_id', conversation_id), ('upstream_task_id', upstream_task_id),
                             ('tool_message_id', tool_message_id)):
            if row[field] is not None and value is not None and row[field] != value:
                raise ValueError('Execution identity conflict')
        conn.execute('''UPDATE experience_tasks SET conversation_id=COALESCE(conversation_id,?),
            upstream_task_id=COALESCE(upstream_task_id,?),tool_message_id=COALESCE(tool_message_id,?),
            kind=CASE WHEN ? THEN 'research' ELSE kind END WHERE attempt_id=?''',
                     (conversation_id, upstream_task_id, tool_message_id, research, attempt_id))
        if status == 'completed':
            if row['upstream_completed_at'] is not None:
                return False
            # A late result may end an execution dependency, never revive credit.
            terminal = row['settlement'] != 'reserved'
            phase = row['phase'] if terminal else ('delivery_ready' if body else 'upstream_completed')
            conn.execute('''UPDATE experience_tasks SET phase=?,upstream_completed_at=?,
                result_expires_at=?,result_body=?,execution_unknown=0,depends_on_account=?,
                updated_at=? WHERE attempt_id=?''',
                         (phase, ts, ts + RESULT_SECONDS, None if terminal else body,
                          int(not terminal and body is None), ts, attempt_id))
        elif row['upstream_completed_at'] is None and row['settlement'] == 'reserved':
            if status == 'running':
                if progress_marker is not None and row['progress_marker'] == progress_marker:
                    return True
                conn.execute("""UPDATE experience_tasks SET phase='running',last_progress_at=?,
                    unknown_since=NULL,execution_unknown=0,updated_at=?,progress_marker=?
                    WHERE attempt_id=?""", (ts, ts, progress_marker, attempt_id))
            else:
                conn.execute("""UPDATE experience_tasks SET phase='unknown',
                    unknown_since=COALESCE(unknown_since,?),execution_unknown=1,updated_at=? WHERE attempt_id=?""",
                             (ts, ts, attempt_id))
        return True


def _release(conn, row, ts, *, phase='failed', reason='unavailable', ended=False):
    if row['settlement'] == 'reserved':
        changed = conn.execute("""UPDATE trial_reservations SET status='released',updated_at=?
            WHERE res_id=? AND email=? AND seed=? AND status='reserved'""",
                               (ts,row['reservation_id'],row['email'],row['seed'])).rowcount
        if not changed:
            raise store.StoreError('Task reservation no longer owned')
        conn.execute('''UPDATE experience_tasks SET settlement='released',phase=?,failure_reason=?,
            result_body=NULL,execution_unknown=?,depends_on_account=?,updated_at=? WHERE attempt_id=?''',
                     (phase, reason, int(not ended), int(not ended), ts, row['attempt_id']))
    elif ended:
        conn.execute('UPDATE experience_tasks SET execution_unknown=0,depends_on_account=0 WHERE attempt_id=?',
                     (row['attempt_id'],))


def _expire(conn, row, ts):
    if row['result_expires_at'] is None or ts < row['result_expires_at']:
        return False
    _release(conn, row, ts, phase='delivery_expired', reason='delivery_expired', ended=True)
    conn.execute('UPDATE experience_tasks SET result_body=NULL WHERE attempt_id=?', (row['attempt_id'],))
    return True


def finish_delivery(attempt_id: str, *, complete: bool, now: int | None = None) -> bool:
    """Trusted server transport callback; never accept a browser success claim."""
    if type(complete) is not bool:
        raise ValueError('Invalid delivery evidence')
    ts = _stamp(now)
    with _transaction() as conn:
        row = _get(conn, attempt_id)
        if row is None or ts < row['updated_at']:
            return False
        if _expire(conn, row, ts) or row['settlement'] != 'reserved':
            return False
        if not complete or row['upstream_completed_at'] is None or not row['submission_count']:
            return False
        changed = conn.execute("""UPDATE trial_reservations SET status='settled',updated_at=?
            WHERE res_id=? AND seed=? AND email=? AND status='reserved'""",
                               (ts,row['reservation_id'],row['seed'],row['email'])).rowcount
        if not changed:
            raise store.StoreError('Task reservation no longer owned')
        from utils import trial_window
        if trial_window.get(conn, row['email'], row['seed']) is None:
            changed = conn.execute(
                'UPDATE trial_grants SET used=used+1,updated_at=? '
                'WHERE email=? AND seed=? AND used<total',
                (ts, row['email'], row['seed'])).rowcount
            if not changed:
                raise store.StoreError('Task quota unavailable')
        conn.execute('INSERT INTO usage_events(seed,account,kind,created_at) VALUES (?,?,?,?)',
                     (row['seed'],row['account_id'],row['kind'],ts))
        conn.execute("""UPDATE experience_tasks SET phase='delivered',settlement='settled',
            execution_unknown=0,depends_on_account=0,delivered_at=COALESCE(delivered_at,?),updated_at=? WHERE attempt_id=?""", (ts,ts,attempt_id))
        from utils import referrals
        referrals._success(conn, row['email'], "experience:" + attempt_id, ts)
        return True


def reconcile(attempt_id: str, lease: str, *, now: int | None = None) -> bool:
    """Apply fault/deadline bounds. This never submits or queries upstream."""
    ts = _stamp(now)
    with _transaction() as conn:
        row = _get(conn, attempt_id)
        if not _leased(row, lease, ts):
            return False
        if _expire(conn, row, ts) or row['settlement'] != 'reserved':
            return True
        bound = 600 if row['kind'] == 'chat' else 7200
        if row['upstream_completed_at'] is not None:
            if row['result_body'] is None and ts >= row['upstream_completed_at'] + bound:
                _release(conn,row,ts,reason='delivery_unavailable',ended=True)
        else:
            unknown = row['unknown_since']
            if unknown is None:
                idle = 600 if row['kind'] == 'chat' else 1800
                if ts < row['last_progress_at'] + idle:
                    return True
                unknown = row['last_progress_at'] + idle
                conn.execute("""UPDATE experience_tasks SET phase='unknown',unknown_since=?,
                    execution_unknown=1,updated_at=? WHERE attempt_id=?""", (unknown,ts,attempt_id))
            if ts >= unknown + bound:
                _release(conn,row,ts,reason='execution_unknown',ended=not row['submission_count'])
        return True


def fail(attempt_id: str, lease: str, *, reason: str, execution_ended: bool,
         now: int | None = None) -> bool:
    _text(reason, 'failure reason')
    if type(execution_ended) is not bool:
        raise ValueError('Invalid execution evidence')
    ts = _stamp(now)
    with _transaction() as conn:
        row = _get(conn, attempt_id)
        if not _leased(row, lease, ts):
            return False
        _release(conn,row,ts,reason=reason,ended=execution_ended or row['upstream_completed_at'] is not None)
        return True
