"""Mirror-owned execution grants; all mutations require a Db write transaction.

Persistent content identities are never reused. Reclamation frees capacity only.
HTTP disconnect is not task completion; only an authoritative terminal event
can release a long-running task. Upstream reconciliation belongs to integration.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

from . import clock, serviceability
from .errors import Denied, SoldOut

DEFAULT_ACCOUNT_LIMIT = 8


@dataclass(frozen=True)
class Lease:
    lease_id: str
    account_id: str
    tier: str
    owner_id: int

    @property
    def seat(self) -> str:
        return f'pb-{self.owner_id}'

    @property
    def binding_id(self) -> str:
        return f'b-{self.owner_id}'


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _eligible_on(conn, at):
    rows = conn.execute(serviceability.SELECT +
        " WHERE a.tier IN ('free','plus','pro') AND a.purpose<>'off'").fetchall()
    return [r for r in rows if serviceability.eligible(r, at=at)]


def capacity_on(conn, at: int | None = None) -> dict:
    at = clock.now() if at is None else at
    result = {tier: {'total': 0, 'free': 0} for tier in ('free', 'plus', 'pro')}
    for row in _eligible_on(conn, at):
        item = result[row['tier']]
        item['total'] += 1
        item['free'] += 1
    return result


def _lease(row) -> Lease:
    return Lease(row['lease_id'], row['account_id'], row['tier'], row['owner_id'])


def select_account_on(conn, candidates, occupied, *, account_limit):
    """Prefer processing headroom without confusing task capacity with seats.

    A lease/reservation does not reserve a generation slot. Existing account
    bindings stay fixed, and all-busy pools can still allocate available seats.
    """
    if account_limit < 1:
        raise ValueError('Account processing capacity must be positive')
    running = dict(conn.execute("SELECT l.account_id,COUNT(*) FROM pb_tasks t "
        "JOIN pb_leases l USING(lease_id) WHERE t.state='running' AND t.kind<>'upload' GROUP BY l.account_id"))
    return min(candidates, key=lambda r: (
        running.get(r['account_id'], 0) >= account_limit,
        occupied.get(r['account_id'], 0), r['account_id']))


def sweep_on(conn, at):
    # Access ends at the hard deadline even while a task is still executing.
    changed=conn.execute("UPDATE pb_leases SET released_at=?,release_reason='expired' WHERE released_at IS NULL AND expires_at<=?",(at,at)).rowcount
    from .commerce import release_empty_on
    release_empty_on(conn,at)
    return changed


def start_task_on(conn, lease_id: str, task_id: str, kind: str, at: int) -> None:
    if kind not in ('chat', 'upload', 'research') or not task_id or len(task_id) > 128:
        raise Denied('任务参数无效。')
    lease = conn.execute('SELECT * FROM pb_leases WHERE lease_id=? AND released_at IS NULL AND expires_at>?',
                         (lease_id,at)).fetchone()
    if lease is None:
        raise Denied('席位已释放，请返回首页。')
    existing = conn.execute('SELECT * FROM pb_tasks WHERE task_id=?', (task_id,)).fetchone()
    if existing:
        if existing['lease_id'] != lease_id or existing['kind'] != kind:
            raise Denied('任务身份不匹配。')
        return
    conn.execute("INSERT INTO pb_tasks(task_id,lease_id,kind,state,started_at,finished_at) VALUES (?,?,?,'running',?,NULL)",
                 (task_id, lease_id, kind, at))
    conn.execute('UPDATE pb_leases SET activity_at=MAX(activity_at,?) WHERE lease_id=?', (at, lease_id))


def finish_task_on(conn, lease_id: str, task_id: str, state: str, at: int) -> bool:
    if state not in ('completed', 'failed', 'cancelled'):
        raise Denied('任务终态无效。')
    changed = conn.execute("UPDATE pb_tasks SET state=?,finished_at=? "
        "WHERE task_id=? AND lease_id=? AND state='running'", (state, at, task_id, lease_id)).rowcount
    if not changed:
        conn.execute("UPDATE pb_task_recovery SET late_terminal=? WHERE task_id=? AND released_at IS NOT NULL AND task_id IN (SELECT task_id FROM pb_tasks WHERE lease_id=?)", (state, task_id, lease_id))
    if changed:
        conn.execute('UPDATE pb_leases SET activity_at=MAX(activity_at,?) WHERE lease_id=?', (at, lease_id))
        from .commerce import release_empty_on
        release_empty_on(conn,at)
    return bool(changed)


def _grant_row(conn, ticket: str):
    return conn.execute('SELECT l.*,l.expires_at AS grant_expires_at,t.expires_at AS ticket_expires_at,t.used_at FROM pb_tickets t '
                        'JOIN pb_leases l USING(lease_id) WHERE t.ticket_hash=?', (_digest(ticket),)).fetchone()


def consume_on(conn, ticket: str, at: int):
    from .entry import Grant
    sweep_on(conn, at)
    row = _grant_row(conn, ticket)
    if (not row or row['used_at'] is not None or row['ticket_expires_at'] <= at or row['grant_expires_at'] <= at
            or row['released_at'] is not None
            or serviceability.serviceable_on(conn, row['account_id']) is None):
        raise Denied('进入链接无效或已过期，请重新从首页进入。')
    changed = conn.execute('UPDATE pb_tickets SET used_at=? WHERE ticket_hash=? AND used_at IS NULL',
                           (at, _digest(ticket))).rowcount
    if changed != 1:
        raise Denied('进入链接无效或已过期，请重新从首页进入。')
    lease = _lease(row)
    # Browser credential expiry is separate from the server's idle lease check.
    return Grant('', lease.account_id, lease.seat, row["grant_expires_at"], lease.binding_id, ticket)


def validate_on(conn, ticket: str, account_id: str, seat: str, binding_id: str, at: int) -> bool:
    row = _grant_row(conn, ticket)
    if not row or row['used_at'] is None or row['released_at'] is not None or row['grant_expires_at'] <= at:
        return False
    lease = _lease(row)
    if (lease.account_id, lease.seat, lease.binding_id) != (account_id, seat, binding_id):
        return False
    return serviceability.serviceable_on(conn, account_id) is not None



def activity_on(conn, ticket, account_id, seat, binding_id, at, *, touch=False):
    """Server-clock lease status; only explicit foreground interaction renews."""
    if not validate_on(conn, ticket, account_id, seat, binding_id, at):
        raise Denied('席位已失效，请返回首页。')
    row = _grant_row(conn, ticket)
    if touch:
        conn.execute('UPDATE pb_leases SET activity_at=MAX(activity_at,?) WHERE lease_id=?',
                     (at, row['lease_id']))
    running = conn.execute("SELECT 1 FROM pb_tasks WHERE lease_id=? AND state='running'",
                           (row['lease_id'],)).fetchone() is not None
    from . import public_recovery
    result = {'idle_seconds': 0,
              'running': running}
    recovery = public_recovery.notice_on(conn, row['lease_id'])
    if recovery:
        result['recovery'] = recovery
    return result


def claim_on(conn, account_id: str, seat: str, content_id: str, binding_id: str, at: int) -> bool:
    if not content_id or len(content_id) > 512:
        return False
    owner = conn.execute("SELECT owner_id FROM pb_leases WHERE account_id=? AND released_at IS NULL "
                          "AND 'pb-'||owner_id=? AND 'b-'||owner_id=?", (account_id, seat, binding_id)).fetchone()
    if owner is None:
        return False
    return conn.execute('INSERT INTO pb_content VALUES (?,?,?,?) ON CONFLICT DO NOTHING',
                         (account_id, content_id, owner['owner_id'], at)).rowcount == 1


def snapshot_on(conn, account_id: str) -> dict:
    bindings = {f"pb-{r[0]}": f"b-{r[0]}" for r in conn.execute(
        'SELECT owner_id FROM pb_leases WHERE account_id=? AND released_at IS NULL', (account_id,))}
    owned = {r['content_id']: f"pb-{r['owner_id']}@b-{r['owner_id']}" for r in conn.execute(
        'SELECT content_id,owner_id FROM pb_content WHERE account_id=?', (account_id,))}
    return dict(owned=owned, bindings=bindings, released={})


def admit_task_on(conn, ticket: str, account_id: str, seat: str, binding_id: str,
                  task_id: str, kind: str, at: int, *, account_limit: int, continuation: bool = False) -> str:
    if account_limit < 1:
        raise ValueError('Account processing capacity must be positive')
    if not validate_on(conn, ticket, account_id, seat, binding_id, at):
        raise Denied('席位已失效，请返回首页。')
    lease = _grant_row(conn, ticket)
    old = conn.execute('SELECT * FROM pb_tasks WHERE task_id=?', (task_id,)).fetchone()
    if old:
        if old['lease_id'] != lease['lease_id'] or old['kind'] != kind or old['state'] != 'running':
            raise Denied('任务身份已失效。')
        return lease['lease_id']
    from .public_drain import require_open_on
    require_open_on(conn, continuation=continuation and kind == 'upload')
    # File transfer/processing is bounded independently of model generations.
    # Both classes remain durable work for lease lifetime and recovery; chat and
    # research still share one generation limit across all visitors.
    running = conn.execute("SELECT COUNT(*) FROM pb_tasks t JOIN pb_leases l USING(lease_id) "
                           "WHERE l.account_id=? AND t.state='running' AND (t.kind='upload')=?",
                           (account_id, int(kind == 'upload'))).fetchone()[0]
    if running >= account_limit:
        raise SoldOut('账号正在处理其他任务，请稍后再试。')
    start_task_on(conn, lease['lease_id'], task_id, kind, at)
    return lease['lease_id']


def observe_task_on(conn, lease_id, task_id, conversation_id, tool_id):
    import re
    if not all(isinstance(v, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', v)
               for v in (conversation_id, tool_id)):
        raise Denied('任务引用无效。')
    row = conn.execute('SELECT t.*,l.owner_id,l.account_id FROM pb_tasks t '
                       'JOIN pb_leases l USING(lease_id) WHERE t.task_id=? AND t.lease_id=?',
                       (task_id, lease_id)).fetchone()
    if row is None or not conn.execute('SELECT 1 FROM pb_content WHERE account_id=? '
            'AND content_id=? AND owner_id=?', (row['account_id'], conversation_id, row['owner_id'])).fetchone():
        raise Denied('任务内容不属于当前访客。')
    if ((row['conversation_id'] and row['conversation_id'] != conversation_id)
            or (row['tool_id'] and row['tool_id'] != tool_id)):
        raise Denied('任务引用不可变。')
    if row['state'] == 'running':
        conn.execute("UPDATE pb_tasks SET kind='research',conversation_id=?,tool_id=? WHERE task_id=?",
                     (conversation_id, tool_id, task_id))



def observe_chat_on(conn, lease_id, task_id, conversation_id, message_id):
    import re
    if not all(isinstance(v, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', v)
               for v in (conversation_id, message_id)):
        raise Denied('任务引用无效。')
    row = conn.execute('SELECT t.*,l.owner_id,l.account_id FROM pb_tasks t '
                       'JOIN pb_leases l USING(lease_id) WHERE t.task_id=? AND t.lease_id=?',
                       (task_id, lease_id)).fetchone()
    if row is None or not conn.execute('SELECT 1 FROM pb_content WHERE account_id=? '
            'AND content_id=? AND owner_id=?', (row['account_id'], conversation_id, row['owner_id'])).fetchone():
        raise Denied('任务内容不属于当前访客。')
    if row['conversation_id'] and row['conversation_id'] != conversation_id:
        raise Denied('任务会话不可变。')
    if row['state'] == 'running' and row['kind'] == 'chat':
        conn.execute('UPDATE pb_tasks SET conversation_id=?,message_id=? WHERE task_id=?',
                     (conversation_id, message_id, task_id))


def observe_upload_on(conn, lease_id, task_id, file_ids):
    import re
    if (not isinstance(file_ids, list) or not 1 <= len(file_ids) <= 100
            or not all(isinstance(v, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', v) for v in file_ids)):
        raise Denied('上传引用无效。')
    row = conn.execute('SELECT t.*,l.owner_id,l.account_id FROM pb_tasks t '
        'JOIN pb_leases l USING(lease_id) WHERE t.task_id=? AND t.lease_id=?',
        (task_id, lease_id)).fetchone()
    if row is None or row['kind'] != 'upload':
        raise Denied('上传任务无效。')
    files = sorted(set(file_ids))
    for file_id in files:
        if not conn.execute('SELECT 1 FROM pb_content WHERE account_id=? AND content_id=? AND owner_id=?',
                            (row['account_id'], file_id, row['owner_id'])).fetchone():
            raise Denied('文件不属于当前访客。')
    old = [r[0] for r in conn.execute('SELECT file_id FROM pb_task_files WHERE task_id=? ORDER BY file_id', (task_id,))]
    if old and old != files:
        raise Denied('上传引用不可变。')
    if row['state'] == 'running' and not old:
        conn.executemany('INSERT INTO pb_task_files VALUES (?,?)', [(task_id, f) for f in files])


def pending_tasks_on(conn, *, after=None):
    after = after or (-1, '')
    rows = [dict(r) for r in conn.execute("SELECT t.*,l.release_reason,l.account_id,'pb-'||l.owner_id AS seat,"
        "'b-'||l.owner_id AS binding_id FROM pb_tasks t JOIN pb_leases l USING(lease_id) "
        "WHERE t.state='running' AND (t.conversation_id<>'' OR EXISTS "
        "(SELECT 1 FROM pb_task_files f WHERE f.task_id=t.task_id)) "
        "AND (t.started_at,t.task_id)>(?,?) ORDER BY t.started_at,t.task_id LIMIT 100", after)]
    for row in rows:
        recovery = conn.execute('SELECT * FROM pb_task_recovery WHERE task_id=?', (row['task_id'],)).fetchone()
        row['read_paused'] = bool(recovery and recovery['read_paused'])
        row['recovery_enrolled'] = bool(recovery)
        if row['kind'] == 'upload':
            row['file_ids'] = [r[0] for r in conn.execute('SELECT file_id FROM pb_task_files WHERE task_id=? ORDER BY file_id', (row['task_id'],))]
    return rows


def recovery_seen_on(conn, boot_at: int, at: int) -> bool:
    """Single mirror process deployment: only an authenticated, nonfuture boot is a fence."""
    if boot_at <= 0 or boot_at > at:
        return False
    conn.execute("INSERT INTO pb_recovery_observer VALUES (1,?,?) ON CONFLICT(id) "
                 "DO UPDATE SET boot_at=excluded.boot_at,seen_at=excluded.seen_at", (boot_at, at))
    return True


def recovery_observer_on(conn, at):
    row = conn.execute('SELECT boot_at,seen_at FROM pb_recovery_observer WHERE id=1').fetchone()
    return dict(row) if row and 0 <= at - row['seen_at'] <= 120 and row['boot_at'] <= at else None


def task_recovery_rows_on(conn, at, *, after=None):
    observer = recovery_observer_on(conn, at)
    rows = [dict(r) for r in conn.execute(
        "SELECT t.*,l.account_id,EXISTS(SELECT 1 FROM pb_task_files f WHERE f.task_id=t.task_id) AS has_files "
        "FROM pb_tasks t JOIN pb_leases l USING(lease_id) WHERE t.state='running' "
        "AND (t.started_at,t.task_id)>(?,?) ORDER BY t.started_at,t.task_id LIMIT 100", after or (-1,''))]
    for row in rows:
        known = bool(row['conversation_id'] or row['message_id'] or row['tool_id'] or row['has_files'])
        recovery = conn.execute('SELECT * FROM pb_task_recovery WHERE task_id=?', (row['task_id'],)).fetchone()
        row['recovery_status'] = ('失联核验 · ' + recovery['reason']) if recovery else ('待核验' if known else '状态未知')
        row['deadline_at'] = recovery['deadline_at'] if recovery else None
        row['can_abandon'] = bool(not known and observer and row['started_at'] < observer['boot_at'])
    return rows


def abandon_unknown_on(conn, task_id, started_at, actor, reason, at):
    """Explicit local cancellation only; upstream success is never inferred."""
    reason = reason.strip()
    observer = recovery_observer_on(conn, at)
    if not observer or not reason or len(reason) > 300:
        raise Denied('恢复器未就绪或审计原因无效，请刷新核验。')
    row = conn.execute("SELECT * FROM pb_tasks t WHERE task_id=? AND started_at=? "
        "AND state='running' AND started_at<? AND conversation_id='' AND message_id='' AND tool_id='' "
        "AND NOT EXISTS(SELECT 1 FROM pb_task_files f WHERE f.task_id=t.task_id)",
        (task_id, started_at, observer['boot_at'])).fetchone()
    if row is None:
        raise Denied('任务已变化、仍可能有本地连接或已有上游编号，不能释放。')
    finish_task_on(conn, row['lease_id'], task_id, 'cancelled', at)
    conn.execute('INSERT INTO audit_events(actor,action,target,detail,created_at) VALUES (?,?,?,?,?)',
        (actor, 'public.task.abandon', task_id,
         'Local tracking abandoned after mirror restart; upstream state UNKNOWN; '
         'no conversation/message/tool/file reference. Not a successful completion. '
         'Mirror boot: ' + str(observer['boot_at']) + '; operator reason: ' + reason, at))
