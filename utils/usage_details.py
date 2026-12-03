"""Task-level usage, without prompts, responses or upstream credentials.

Paid producers call start once on admission and finish after trusted transport
completion. Async research retains immutable execution IDs on that same row;
original-parent observations can finish it after a process restart. These IDs
never enter the public usage projection. Pre-migration rows have no recoverable
linkage and are left unchanged rather than guessed. Trial detail is projected
from the existing settlement ledger. Old
counters remain explicitly separate; successful trial events are subtracted only
where their exact seed/account/kind/timestamp provenance matches.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
import csv
import io
import secrets
import sqlite3
import time

from utils import store

KINDS = ('chat', 'research', 'image', 'voice', 'search', 'unknown')
OUTCOMES = ('processing', 'success', 'failed', 'cancelled')
FIELDS = ('request_id', 'generation_kind', 'outcome', 'trial_charge', 'occurred_at')


def migrate(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS usage_details (
        request_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, entitlement_id TEXT NOT NULL,
        generation_kind TEXT NOT NULL, outcome TEXT NOT NULL DEFAULT 'processing',
        occurred_at INTEGER NOT NULL, finished_at INTEGER)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_usage_details_owner ON usage_details(user_id,occurred_at)')
    columns = {row[1] for row in conn.execute('PRAGMA table_info(usage_details)')}
    for name, kind in (('account_id', 'TEXT'), ('generation', 'INTEGER'),
                       ('conversation_id', 'TEXT'), ('tool_message_id', 'TEXT'),
                       ('upstream_task_id', 'TEXT'), ('next_scan_at', 'INTEGER')):
        if name not in columns:
            conn.execute('ALTER TABLE usage_details ADD COLUMN ' + name + ' ' + kind)
    conn.execute('CREATE INDEX IF NOT EXISTS idx_usage_details_parent ON usage_details(conversation_id)')


@contextmanager
def _connection():
    try:
        with store._WRITE_LOCK, closing(store._connect()) as conn:
            conn.row_factory = sqlite3.Row
            with conn:
                yield conn
    except sqlite3.Error as exc:
        raise store.StoreError('Usage detail storage unavailable') from exc


def _text(value, name):
    if not isinstance(value, str) or not value.strip() or len(value) > 512:
        raise ValueError('Invalid ' + name)
    return value


def _timestamp(value):
    if value is None:
        return int(time.time())
    if type(value) is not int or not 0 <= value <= 253402300799:
        raise ValueError('Invalid timestamp')
    return value


def start(*, user_id: str, entitlement_id: str, generation_kind: str = 'unknown',
          request_id: str | None = None, now: int | None = None,
          account_id: str | None = None, generation: int | None = None) -> str:
    request_id = _text(request_id or 'req_' + secrets.token_hex(16), 'request ID')
    _text(user_id, 'user ID')
    _text(entitlement_id, 'entitlement ID')
    if generation_kind not in KINDS:
        raise ValueError('Invalid generation kind')
    if account_id is not None:
        _text(account_id, 'account ID')
        if type(generation) is not int or generation < 1:
            raise ValueError('Invalid entitlement generation')
    elif generation is not None:
        raise ValueError('Missing execution account')
    with _connection() as conn:
        owner = conn.execute('SELECT user_id FROM user_entitlements WHERE entitlement_id=?', (entitlement_id,)).fetchone()
        if not owner or owner[0] != user_id:
            from utils import free_access, test_access, promotions
            if entitlement_id == 'free':
                grant = free_access.live(conn, user_id, _timestamp(now))
            elif entitlement_id in promotions.EIDS:
                grant = promotions.live(conn, user_id, entitlement_id, _timestamp(now))
            else:
                grant = test_access.live(conn, user_id, entitlement_id, _timestamp(now))
            expected = (account_id, generation)
            from gateway.chat_access import current, authorization_context
            context, base = current(), authorization_context()
            if (context and base and context.is_test and context.is_continuation
                    and (context.user_id, context.entitlement_id, context.account_id, context.generation)
                        == (user_id, entitlement_id, account_id, generation)):
                expected = (base.account_id, base.generation)
            if not grant or (grant.account_id, grant.generation) != expected:
                raise ValueError('Usage ownership mismatch')
        previous = conn.execute('SELECT user_id,entitlement_id,generation_kind,account_id,generation FROM usage_details WHERE request_id=?',
                                (request_id,)).fetchone()
        identity = (user_id, entitlement_id, generation_kind, account_id, generation)
        if previous and tuple(previous) != identity:
            raise ValueError('Usage request identity conflict')
        conn.execute('INSERT OR IGNORE INTO usage_details '
                     '(request_id,user_id,entitlement_id,generation_kind,account_id,generation,occurred_at) VALUES (?,?,?,?,?,?,?)',
                     (request_id, *identity, _timestamp(now)))
    return request_id


def finish(request_id: str, *, outcome: str, now: int | None = None) -> bool:
    _text(request_id, 'request ID')
    if outcome not in OUTCOMES[1:]:
        raise ValueError('Invalid final outcome')
    stamp = _timestamp(now)
    with _connection() as conn:
        changed = bool(conn.execute("UPDATE usage_details SET outcome=?,finished_at=? "
                                 "WHERE request_id=? AND outcome='processing' AND occurred_at<=?",
                                 (outcome, stamp, request_id, stamp)).rowcount)
        if changed and outcome == 'success':
            from utils import referrals
            owner = conn.execute("SELECT u.email FROM usage_details d JOIN user_auth u ON u.user_id=d.user_id WHERE d.request_id=?", (request_id,)).fetchone()
            if owner:
                referrals._success(conn, owner[0], "usage:" + request_id, stamp)
        return changed


@dataclass(frozen=True)
class PaidResearch:
    """Original execution linkage only; never a second task or billing ledger."""
    request_id: str
    user_id: str
    entitlement_id: str
    account_id: str
    generation: int
    conversation_id: str
    tool_message_id: str
    upstream_task_id: str

    def matches(self, context):
        if getattr(context, 'is_continuation', False):
            return (self.user_id == context.user_id and self.account_id == context.account_id
                    and self.conversation_id == context.source_conversation_id
                    and self.entitlement_id in (context.entitlement_id, context.source_entitlement_id))
        return (self.user_id, self.entitlement_id, self.account_id, self.generation) == (
            context.user_id, context.entitlement_id, context.account_id, context.generation)


def bind_research(request_id, *, conversation_id=None, tool_message_id=None, upstream_task_id=None):
    """Persist only IDs observed on this admitted upstream SSE; never rebind."""
    fields = {'conversation_id': conversation_id, 'tool_message_id': tool_message_id,
              'upstream_task_id': upstream_task_id}
    fields = {key: _text(value, key) for key, value in fields.items() if value is not None}
    if not fields:
        return
    with _connection() as conn:
        row = conn.execute('SELECT * FROM usage_details WHERE request_id=?', (request_id,)).fetchone()
        if not row or row['outcome'] != 'processing' or not row['account_id']:
            return
        if any(row[key] is not None and row[key] != value for key, value in fields.items()):
            raise store.StoreError('Paid research execution identity conflict')
        assignments = ','.join(key + '=COALESCE(' + key + ',?)' for key in fields)
        if tool_message_id and upstream_task_id:
            assignments += ",generation_kind='research'"
        conn.execute('UPDATE usage_details SET ' + assignments + ' WHERE request_id=?',
                     (*fields.values(), request_id))


def research_records(*, conversation_id=None, due_at=None, limit=100):
    where = ["generation_kind='research'", 'account_id IS NOT NULL', 'generation IS NOT NULL',
             'conversation_id IS NOT NULL', 'tool_message_id IS NOT NULL', 'upstream_task_id IS NOT NULL']
    args = []
    if conversation_id is not None:
        where.append('conversation_id=?')
        args.append(conversation_id)
    if due_at is not None:
        where.extend(["outcome='processing'", 'COALESCE(next_scan_at,0)<=?'])
        args.append(_timestamp(due_at))
    columns = ','.join(PaidResearch.__dataclass_fields__)
    with _connection() as conn:
        available = {row[1] for row in conn.execute('PRAGMA table_info(usage_details)')}
        required = set(PaidResearch.__dataclass_fields__) | {'next_scan_at'}
        if not required <= available:
            # Old rows remain visible through query(), but cannot prove the
            # original execution. A read must neither migrate nor invent IDs.
            return []
        rows = conn.execute('SELECT ' + columns + ' FROM usage_details WHERE ' + ' AND '.join(where)
                            + ' ORDER BY COALESCE(next_scan_at,0),occurred_at,request_id LIMIT ?',
                            (*args, limit)).fetchall()
        return [PaidResearch(**dict(row)) for row in rows]


def claim_research_scan(request_id, *, now=None):
    """Atomic cadence claim, including failures; no new polling loop or task."""
    ts = _timestamp(now)
    with _connection() as conn:
        return bool(conn.execute("UPDATE usage_details SET next_scan_at=? WHERE request_id=? "
                                 "AND outcome='processing' AND COALESCE(next_scan_at,0)<=?",
                                 (ts + 60, request_id, ts)).rowcount)


@dataclass(frozen=True)
class Filters:
    generation_kind: str = ''
    outcome: str = ''
    since: int = 0
    until: int | None = None
    request_id: str = ''
    limit: int = 500
    email: str = ''

    def __post_init__(self):
        if self.generation_kind and self.generation_kind not in KINDS:
            raise ValueError('Invalid generation kind')
        if self.outcome and self.outcome not in OUTCOMES:
            raise ValueError('Invalid outcome')
        if type(self.limit) is not int or not 1 <= self.limit <= 10000:
            raise ValueError('Limit must be between 1 and 10000')
        _timestamp(self.since)
        if self.until is not None and _timestamp(self.until) < self.since:
            raise ValueError('End must not precede start')
        if len(self.request_id) > 512 or len(self.email) > 320:
            raise ValueError('Filter too long')


_DETAIL_SQL = '''WITH detail AS (
    SELECT d.request_id,d.generation_kind,d.outcome,0 AS trial_charge,d.occurred_at,u.email
      FROM usage_details d JOIN user_auth u ON u.user_id=d.user_id
    UNION ALL
    SELECT t.attempt_id,t.kind,
      CASE WHEN t.settlement='settled' THEN 'success'
           WHEN t.settlement='released' AND t.failure_reason='cancelled' THEN 'cancelled'
           WHEN t.settlement='released' THEN 'failed' ELSE 'processing' END,
      CASE WHEN t.settlement='settled' AND NOT EXISTS(SELECT 1 FROM trial_windows w WHERE w.email=t.email AND w.seed=t.seed) THEN 1 ELSE 0 END,t.created_at,t.email
      FROM experience_tasks t JOIN user_auth u ON u.email=t.email AND u.seed=t.seed
) '''


def query(*, email: str | None, filters: Filters | None = None) -> dict:
    """email=None is an explicitly administrator-authorized query only."""
    filters = filters or Filters()
    if email is not None:
        _text(email, 'email')
    where, values = ['occurred_at>=?'], [filters.since]
    for field, value in (('email', email if email is not None else filters.email),
                         ('generation_kind', filters.generation_kind), ('outcome', filters.outcome),
                         ('request_id', filters.request_id)):
        if value:
            where.append(field + '=?')
            values.append(value)
    if filters.until is not None:
        where.append('occurred_at<?')
        values.append(filters.until)
    suffix = ' WHERE ' + ' AND '.join(where)
    with _connection() as conn:
        columns = ','.join(FIELDS) + (',email AS user_email' if email is None else '')
        rows = conn.execute(_DETAIL_SQL + 'SELECT ' + columns + ' FROM detail' + suffix +
                            ' ORDER BY occurred_at DESC,request_id LIMIT ?', (*values, filters.limit)).fetchall()
        grouped = conn.execute(_DETAIL_SQL + 'SELECT outcome,COUNT(*),SUM(trial_charge) FROM detail' +
                               suffix + ' GROUP BY outcome', values).fetchall()
        summary = {'total': 0, **{key: 0 for key in OUTCOMES}, 'trial_charged': 0}
        for outcome, count, charged in grouped:
            summary[outcome] = count
            summary['total'] += count
            summary['trial_charged'] += charged
        legacy = _legacy(conn, email if email is not None else filters.email, filters)
    return {'records': [dict(row) for row in rows], 'summary': summary, 'legacy_summary': legacy}


def _legacy(conn, email, filters):
    # Legacy rows have neither request ID nor reliable outcome. Such filters
    # must not manufacture matching facts.
    if filters.outcome or filters.request_id or filters.generation_kind:
        return []
    where, values = ['e.created_at>=?'], [max(filters.since, int(time.time()) - 30 * 86400)]
    if email:
        where.append('u.email=?')
        values.append(email)
    if filters.until is not None:
        where.append('e.created_at<?')
        values.append(filters.until)
    rows = conn.execute('''WITH counters AS (
        SELECT e.*,ROW_NUMBER() OVER (PARTITION BY e.seed,e.account,e.kind,e.created_at ORDER BY e.id) AS n
        FROM usage_events e JOIN user_auth u ON u.seed=e.seed WHERE ''' + ' AND '.join(where) + '''
    ) SELECT date(e.created_at,'unixepoch','localtime') AS date,e.kind,COUNT(*) AS count FROM counters e
      WHERE e.n > (SELECT COUNT(*) FROM experience_tasks t JOIN trial_reservations r ON r.res_id=t.reservation_id
                   WHERE t.seed=e.seed AND t.account_id=e.account AND t.kind=e.kind
                   AND r.updated_at=e.created_at AND r.status='settled' AND t.settlement='settled')
      GROUP BY date,e.kind ORDER BY date DESC,e.kind''', values).fetchall()
    return [dict(row) for row in rows]


def csv_text(records, *, admin=False):
    fields = FIELDS + (('user_email',) if admin else ())
    output = io.StringIO(newline='')
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction='ignore')
    writer.writeheader()
    for record in records:
        row = {}
        for field in fields:
            value = str(record.get(field, ''))
            row[field] = "'" + value if value.lstrip().startswith(('=', '+', '-', '@')) else value
        writer.writerow(row)
    return '\ufeff' + output.getvalue()
