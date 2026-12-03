"""Anonymous capacity leases; all mutations require a Db write transaction.

Persistent content identities are never reused. Reclamation frees capacity only.
HTTP disconnect is not task completion; only an authoritative terminal event
can release a long-running task. Upstream reconciliation belongs to integration.
"""
from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass

from . import clock, health, serviceability
from .db import queue_audit
from .errors import Denied, SoldOut

IDLE_SECONDS = 900
# 一辆车能同时坐几个人。合并号池之后，公益号与商业号是同一类库存
# （5 人车），所以公益侧也用 5：借来的商业号由控制面按 5 算，本地号如果仍是
# 3，目录上就会出现「有的 3 有的 5」——同一个池子两种车型，用户看不懂，
# 容量报表也对不上。
#
# 代价是一次有据可查的产品变更：每号并发从 3 提到 5，上游看到的同一账号
# 同时在线人数上升 66%。历史（cdcb24da）把上限从 5 降到 3 时没有留原因，
# 2026-11-21 用户明确要求统一为 5 人车。
SEATS_PER_ACCOUNT = 5
DEFAULT_ACCOUNT_LIMIT = 8
COOKIE = '__Host-cs_public'

#: 新准入可接受的最大健康年龄。白天每 2 小时探一趟（`health.DAY_INTERVAL`），
#: 留一个周期的余量：错过一趟不会立刻把整个池子清空，但两趟没探到就必须
#: 停止把账号展示给新访客。4 小时。
HEALTH_MAX_AGE = 2 * health.DAY_INTERVAL


@dataclass(frozen=True)
class Lease:
    lease_id: str
    account_id: str
    tier: str
    owner_id: int
    # T2: why a returning visitor was not placed on their familiar account ('' = not switched).
    switched: str = ''

    @property
    def seat(self) -> str:
        return f'pb-{self.owner_id}'

    @property
    def binding_id(self) -> str:
        return f'b-{self.owner_id}'


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_visitor_on(conn, at: int) -> str:
    token = secrets.token_urlsafe(32)
    conn.execute('INSERT INTO pb_visitors VALUES (?,?)', (_digest(token), at))
    return token


def resolve_visitor_on(conn, token: str) -> str | None:
    if not isinstance(token, str) or not 40 <= len(token) <= 64:
        return None
    return token if conn.execute('SELECT 1 FROM pb_visitors WHERE visitor_hash=?',
                                 (_digest(token),)).fetchone() else None


def fresh_health_on(conn, at):
    """The accounts whose latest health observation is young enough to admit.

    A missing row is *not* fresh: never having probed an account is exactly the
    state that made stale Free accounts look available. ``checked_at > at`` is
    excluded too, so a clock jump cannot make a future-dated row immortal.
    """
    return {r[0] for r in conn.execute(
        'SELECT account_id FROM account_health WHERE checked_at>? AND checked_at<=?',
        (at - HEALTH_MAX_AGE, at))}


def _serving_sites_table(conn):
    """Migration 0046 前的库没有 account_serving_sites；一律先探表存在。"""
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_serving_sites'"
    ).fetchone() is not None


def _seat_cap_for(conn, aid):
    if not _serving_sites_table(conn):
        return SEATS_PER_ACCOUNT
    site_row = conn.execute(
        "SELECT public_seats FROM account_serving_sites WHERE account_id=?", (aid,)
    ).fetchone()
    return site_row['public_seats'] if site_row else SEATS_PER_ACCOUNT



def _eligible_on(conn, at):
    """公益站专用：只选 site='public' 且健康可服务的号。

    席位容量来自 account_serving_sites.public_seats（默认3）。
    account_serving_sites 表在 migration 0046 中创建。
    未激活时（无任何 account_serving_sites 行）退化为旧行为（purpose<>'off'），
    公益目录正常运行；不能因为控制面未配置就把整个号池清空。
    """
    from .public_breaker import held_out_on
    has_sites_table = _serving_sites_table(conn)
    has_sites = has_sites_table and conn.execute(
        "SELECT 1 FROM account_serving_sites LIMIT 1"
    ).fetchone()
    if not has_sites:
        rows = conn.execute(serviceability.SELECT +
            " WHERE a.tier IN ('free','plus','pro') AND a.purpose<>'off'").fetchall()
    else:
        rows = conn.execute(
            serviceability.SELECT +
            " JOIN account_serving_sites ass ON ass.account_id=a.account_id"
            " WHERE ass.site='public'"
        ).fetchall()
    held = held_out_on(conn)
    fresh = fresh_health_on(conn, at)
    # Known-unhealthy (latest probe session_dead/anonymous) and enforced-breaker
    # accounts get no new admissions. Existing seats are unaffected here.
    # A stale or absent health row is not evidence that the account is alive:
    # the directory must not offer it for a new seat.
    eligible = [r for r in rows if r['account_id'] in fresh
                and serviceability.eligible(r, at=at) and r['account_id'] not in held]
    return [{**dict(r), 'pool_policy': 'public_shared'} for r in eligible]


def capacity_on(conn, at: int | None = None) -> dict:
    at = clock.now() if at is None else at
    occupied = dict(conn.execute('SELECT account_id,COUNT(*) FROM pb_leases '
                                'WHERE released_at IS NULL GROUP BY account_id'))
    from .public_queue import reserved_on
    for aid, count in reserved_on(conn, at).items():
        occupied[aid] = occupied.get(aid, 0) + count
    # accounts that expose via faces use SUM(display_seats) as capacity
    try:
        faces_cap = dict(conn.execute(
            'SELECT account_id,SUM(display_seats) FROM pb_account_faces GROUP BY account_id'))
    except Exception:
        faces_cap = {}
    result = {tier: {'total': 0, 'free': 0} for tier in ('free', 'plus', 'pro')}
    for row in _eligible_on(conn, at):
        item = result[row['tier']]
        aid = row['account_id']
        if faces_cap and aid in faces_cap:
            cap = faces_cap[aid]
        else:
            cap = _seat_cap_for(conn, aid)
        item['total'] += cap
        item['free'] += max(0, cap - occupied.get(aid, 0))
    return result


def _external(row) -> bool:
    """这条租约是不是从控制面借来的。0043 之前的库没有这一列。"""
    keys = row.keys() if hasattr(row, 'keys') else ()
    return bool(row['external']) if 'external' in keys else False


def external_live(row, at):
    """A borrowed seat never outlives the shared allocator's confirmed hold."""
    if not _external(row):
        return True
    exp = row['shared_expires_at'] if 'shared_expires_at' in row.keys() else None
    return bool(exp) and exp > at


def _lease(row) -> Lease:
    return Lease(row['lease_id'], row['account_id'], row['tier'], row['owner_id'])


def select_account_on(conn, candidates, occupied, *, account_limit, visitor_hash=''):
    """Return to a familiar account whenever it has a free seat and headroom.

    Ordering: processing headroom -> familiar (most recent first) -> recent
    upstream traffic -> running tasks -> occupancy -> stable account key.
    Candidates are already eligible (healthy, not held out) and below the seat
    cap, so a familiar account here always has a free seat. Load balancing
    still decides among unfamiliar accounts and for first-time visitors.
    """
    if account_limit < 1:
        raise ValueError('Account processing capacity must be positive')
    running = dict(conn.execute("SELECT l.account_id,COUNT(*) FROM pb_tasks t "
        "JOIN pb_leases l USING(lease_id) WHERE t.state='running' AND t.kind<>'upload' GROUP BY l.account_id"))
    from .public_load import recent_on
    traffic = recent_on(conn, clock.now())
    history = {}
    if visitor_hash:
        from .public_history import affinity_on
        history = affinity_on(conn, visitor_hash)
    return min(candidates, key=lambda r: (
        running.get(r['account_id'], 0) >= account_limit,
        r['account_id'] not in history,
        -history.get(r['account_id'], 0),
        *(traffic.get(r['account_id'], (0, 0)) if traffic is not None else (0, 0)),
        running.get(r['account_id'], 0) if traffic is not None else 0,
        occupied.get(r['account_id'], 0), r['account_id']))


def _miss_reason_on(conn, visitor_hash, tier, chosen, candidates, occupied, account_limit, at):
    """Why a returning visitor did not land on their most recent familiar account."""
    from .public_breaker import has_tables, held_out_on
    from .public_history import affinity_on
    if not has_tables(conn):
        return None
    history = affinity_on(conn, visitor_hash)
    same_tier = {r[0] for r in conn.execute('SELECT account_id FROM accounts WHERE tier=?', (tier,))}
    familiar = {a: t for a, t in history.items() if a in same_tier}
    if not familiar or chosen in familiar:
        return None
    home = max(familiar, key=familiar.get)
    if home in held_out_on(conn):
        reason = 'breaker'
    elif occupied.get(home, 0) >= _seat_cap_for(conn, home):
        reason = 'full'
    elif home not in {r['account_id'] for r in candidates}:
        reason = 'ineligible'
    elif conn.execute("SELECT COUNT(*) FROM pb_tasks t JOIN pb_leases l USING(lease_id) WHERE l.account_id=? "
                      "AND t.state='running' AND t.kind<>'upload'", (home,)).fetchone()[0] >= account_limit:
        reason = 'busy'
    else:
        reason = 'queue'
    conn.execute('INSERT INTO pb_affinity_misses(visitor_hash,tier,chosen_account,home_account,reason,at) '
                 'VALUES (?,?,?,?,?,?)', (visitor_hash, tier, chosen, home, reason, at))
    return reason


def ensure_free_entitlement_on(conn, subject: str, at: int) -> None:
    """首次进入时建一条免费 entitlement，幂等。"""
    if not subject:
        return
    existing = conn.execute(
        "SELECT 1 FROM pb_free_entitlements WHERE subject=?", (subject,)
    ).fetchone()
    if existing:
        return
    conn.execute(
        "INSERT INTO pb_free_entitlements(subject, tier, pool_policy, created_at) VALUES (?,?,?,?)",
        (subject, 'plus', 'public_shared', at)
    )


def acquire_on(conn, token: str, tier: str, at: int, *, account_limit: int = DEFAULT_ACCOUNT_LIMIT, account_id: str = '', external_tier: str = '', lease_id: str = '', face: int = 0, _queue_claim: bool = False, queue_enabled: bool = True) -> Lease:
    if tier not in ('free', 'plus', 'pro') or not resolve_visitor_on(conn, token):
        raise Denied('匿名身份或档位无效，请刷新首页。')
    digest = _digest(token)
    _signin_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pb_signin_accounts'"
    ).fetchone()
    _subj_row = conn.execute(
        'SELECT subject FROM pb_signin_accounts WHERE visitor_hash=?', (digest,)
    ).fetchone() if _signin_exists else None
    ensure_free_entitlement_on(conn, _subj_row['subject'] if _subj_row else '', at)
    sweep_on(conn, at)
    held = conn.execute('SELECT * FROM pb_leases WHERE visitor_hash=? AND tier=? '
                        'AND released_at IS NULL', (digest, tier)).fetchone()
    if held:
        if account_id and held['account_id'] != account_id:
            raise Denied('请先释放当前席位，再回到原账号续聊。')
        return _lease(held)
    from .public_drain import require_open_on
    require_open_on(conn)
    from .public_queue import reserve_on, reserved_on
    if queue_enabled and not _queue_claim:
        reserve_on(conn, at, account_limit=account_limit)
    occupied = dict(conn.execute('SELECT account_id,COUNT(*) FROM pb_leases '
                                'WHERE released_at IS NULL GROUP BY account_id'))
    for aid, count in reserved_on(conn, at).items():
        occupied[aid] = occupied.get(aid, 0) + count
    if face > 0:
        # face 路径：容量由 face 的 real_seats 控制，不用全账号的 SEATS_PER_ACCOUNT
        candidates = [r for r in _eligible_on(conn, at) if r['tier'] == tier
                      and (not account_id or r['account_id'] == account_id)]
    else:
        def _seat_cap(aid):
            site_row = conn.execute(
                "SELECT public_seats FROM account_serving_sites WHERE account_id=?", (aid,)
            ).fetchone()
            return site_row['public_seats'] if site_row else SEATS_PER_ACCOUNT
        candidates = [r for r in _eligible_on(conn, at) if r['tier'] == tier
                      and (not account_id or r['account_id'] == account_id)
                      and occupied.get(r['account_id'], 0) < _seat_cap_for(conn, r['account_id'])]
    if not candidates and account_id and external_tier:
        # 控制面按大类水位借出来的商业号：它在本地池里不是"可服务"状态
        # （purpose=off / status=paused），容量判断已经由控制面做过。
        # 这里只确认它确实登记在本地账号表里——租约行有外键指过去。
        if not conn.execute('SELECT 1 FROM accounts WHERE account_id=?',
                            (account_id,)).fetchone():
            raise SoldOut('这个账号不在本地账号表里，无法建租约。')
        candidates = [{'account_id': account_id, 'tier': external_tier}]
    if not candidates:
        raise SoldOut('当前没有空余席位，请稍后刷新。原对话不会迁移到其他账号。')
    if face > 0:
        # 在同一事务内原子检查：先确认 face 仍有空位，再继续分配。
        # 两条 SELECT 在同一写事务里，SQLite 的 WAL 保证此时不会有其他写入
        # 插入新租约，所以这次读到的 face_occupied 是当前真实值。
        face_row = conn.execute(
            'SELECT real_seats FROM pb_account_faces WHERE number=?', (face,)).fetchone()
        if face_row:
            face_occupied = conn.execute(
                'SELECT COUNT(*) FROM pb_leases WHERE face=? AND released_at IS NULL',
                (face,)).fetchone()[0]
            if face_occupied >= face_row[0]:
                raise SoldOut('这个席位已满。')
    account = candidates[0] if account_id else select_account_on(
        conn, candidates, occupied, account_limit=account_limit, visitor_hash=digest)
    aid = account['account_id']
    switched = '' if account_id else (_miss_reason_on(conn, digest, tier, aid, candidates, occupied,
                                                       account_limit, at) or '')
    conn.execute('INSERT INTO pb_owners(visitor_hash,account_id) VALUES (?,?) '
                 'ON CONFLICT DO NOTHING', (digest, aid))
    owner = conn.execute('SELECT id FROM pb_owners WHERE visitor_hash=? AND account_id=?',
                         (digest, aid)).fetchone()['id']
    # 控制面借来的号：用它给的租约号，释放时两边一次对上。本地号沿用随机串。
    # 注意用 or 而不是 and：lease_id='' 时 and 会短路返回 ''，导致插入空字符串
    # 触发 UNIQUE 约束失败。
    lease_id = lease_id or secrets.token_urlsafe(24)
    # 0043 之前的库没有 `external` 列。那种库不能正确地服务借来的号
    # （consume 会按本地"可服务"把它拒掉），所以借入直接拒绝而不是静默降级。
    columns = {row[1] for row in conn.execute('PRAGMA table_info(pb_leases)')}
    if external_tier and 'external' not in columns:
        raise SoldOut('数据库尚未迁移到 0043，暂不能借入外部席位。')
    fields = 'lease_id,owner_id,visitor_hash,account_id,tier,created_at,activity_at'
    values = [lease_id, owner, digest, aid, tier, at, at]
    if 'external' in columns:
        fields += ',external'
        values.append(1 if external_tier else 0)
    lease_columns = {row[1] for row in conn.execute('PRAGMA table_info(pb_leases)')}
    if 'face' in lease_columns:
        fields += ',face'
        values.append(face if face > 0 else 0)
    conn.execute(f'INSERT INTO pb_leases({fields}) VALUES ({",".join("?" * len(values))})',
                 values)
    queue_audit(conn, actor='visitor:' + digest[:16], action='seat.assigned', object_type='lease', object_id=lease_id,
                detail={'account_id': aid, 'seat': f'pb-{owner}', 'tier': tier}, at=at)
    return Lease(lease_id, aid, tier, owner, switched)


def sweep_on(conn, at: int) -> int:
    return conn.execute("UPDATE pb_leases SET released_at=?, release_reason='idle' "
        "WHERE released_at IS NULL AND activity_at<=? AND NOT EXISTS "
        "(SELECT 1 FROM pb_tasks t WHERE t.lease_id=pb_leases.lease_id AND state='running')",
        (at, at - IDLE_SECONDS)).rowcount


def release_on(conn, token: str, lease_id: str, at: int, *, force: bool = False) -> bool:
    # Only the explicit user action opts into interruption. Legacy history
    # navigation must not implicitly cancel tasks.
    guard = "" if force else (" AND NOT EXISTS (SELECT 1 FROM pb_tasks t "
                               "WHERE t.lease_id=pb_leases.lease_id AND state='running')")
    visitor = _digest(token)
    released = conn.execute("UPDATE pb_leases SET released_at=?, release_reason='explicit' "
        "WHERE lease_id=? AND visitor_hash=? AND released_at IS NULL" + guard,
        (at, lease_id, visitor)).rowcount == 1
    if released:
        detail = {'reason': 'explicit'}
        if force:
            detail.update(cancelled_tasks=cancel_lease_tasks_on(conn, lease_id, at, 'user_cancelled'),
                          upstream_terminal='unknown')
        queue_audit(conn, actor='visitor:' + visitor[:16], action='seat.released', object_type='lease',
                    object_id=lease_id, detail=detail, at=at)
    return released


def cancel_lease_tasks_on(conn, lease_id: str, at: int, outcome: str) -> int:
    changed = conn.execute("UPDATE pb_tasks SET state='cancelled',finished_at=? "
                           "WHERE lease_id=? AND state='running'", (at, lease_id)).rowcount
    conn.execute("""UPDATE pb_task_recovery SET outcome=?,released_at=?,reason='unproven'
        WHERE task_id IN (SELECT task_id FROM pb_tasks WHERE lease_id=?) AND released_at IS NULL""",
                 (outcome, at, lease_id))
    return changed


def start_task_on(conn, lease_id: str, task_id: str, kind: str, at: int) -> None:
    if kind not in ('chat', 'upload', 'research') or not task_id or len(task_id) > 128:
        raise Denied('任务参数无效。')
    lease = conn.execute('SELECT * FROM pb_leases WHERE lease_id=? AND released_at IS NULL',
                         (lease_id,)).fetchone()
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
    return bool(changed)


def issue_on(conn, token: str, lease_id: str, at: int) -> str:
    lease = conn.execute('SELECT * FROM pb_leases WHERE lease_id=? AND visitor_hash=? '
                         'AND released_at IS NULL', (lease_id, _digest(token))).fetchone()
    if not lease or not external_live(lease, at):
        raise Denied('席位无效，请刷新首页。')
    ticket = secrets.token_urlsafe(32)
    conn.execute('INSERT INTO pb_tickets VALUES (?,?,?,NULL)', (_digest(ticket), lease_id, at + 60))
    return ticket


def _grant_row(conn, ticket: str):
    return conn.execute('SELECT l.*,t.expires_at,t.used_at FROM pb_tickets t '
                        'JOIN pb_leases l USING(lease_id) WHERE t.ticket_hash=?', (_digest(ticket),)).fetchone()


def consume_on(conn, ticket: str, at: int):
    from .entry import Grant
    sweep_on(conn, at)
    row = _grant_row(conn, ticket)
    if (not row or row['used_at'] is not None or row['expires_at'] <= at
            or row['released_at'] is not None
            or not external_live(row, at)
            # 借来的号不按本地"可服务"判断：它在本地就是 paused/off，
            # 凭据由控制面发。容量已经由控制面按大类水位判断过。
            or (not _external(row)
                and serviceability.serviceable_on(conn, row['account_id']) is None)):
        raise Denied('进入链接无效或已过期，请重新从首页进入。')
    changed = conn.execute('UPDATE pb_tickets SET used_at=? WHERE ticket_hash=? AND used_at IS NULL',
                           (at, _digest(ticket))).rowcount
    if changed != 1:
        raise Denied('进入链接无效或已过期，请重新从首页进入。')
    lease = _lease(row)
    # Browser credential expiry is separate from the server's idle lease check.
    return Grant('', lease.account_id, lease.seat, at + 30 * 86400, lease.binding_id, ticket)


def validate_on(conn, ticket: str, account_id: str, seat: str, binding_id: str, at: int) -> bool:
    row = _grant_row(conn, ticket)
    if (not row or row['used_at'] is None or row['released_at'] is not None
            or not external_live(row, at)):
        return False
    lease = _lease(row)
    if (lease.account_id, lease.seat, lease.binding_id) != (account_id, seat, binding_id):
        return False
    if row['activity_at'] <= at - IDLE_SECONDS and not conn.execute(
            "SELECT 1 FROM pb_tasks WHERE lease_id=? AND state='running'", (lease.lease_id,)).fetchone():
        return False
    return _external(row) or serviceability.serviceable_on(conn, account_id) is not None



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
    result = {'idle_seconds': max(0, at - (max(at, row['activity_at']) if touch else row['activity_at'])),
              'running': running}
    from .public_directory import name_on
    account_name = name_on(conn, account_id)
    if account_name:
        result['account_name'] = account_name
    recovery = public_recovery.notice_on(conn, row['lease_id'])
    if recovery:
        result['recovery'] = recovery
    # T1: an enforced breaker or a known-unhealthy probe tells seated tabs to
    # show the local "account unavailable" notice instead of the upstream login.
    from .public_breaker import held_out_on
    if account_id in held_out_on(conn):
        result['account_unavailable'] = True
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
            'AND content_id=?', (row['account_id'], conversation_id)).fetchone():
        raise Denied('任务内容不属于当前账号。')
    if ((row['conversation_id'] and row['conversation_id'] != conversation_id)
            or (row['tool_id'] and row['tool_id'] != tool_id)):
        raise Denied('任务引用不可变。')
    if row['state'] == 'running':
        conn.execute("UPDATE pb_tasks SET kind='research',conversation_id=?,tool_id=? WHERE task_id=?",
                     (conversation_id, tool_id, task_id))
        # Task attribution remains; the retired homepage index is no longer written.



def observe_chat_on(conn, lease_id, task_id, conversation_id, message_id):
    import re
    if not all(isinstance(v, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', v)
               for v in (conversation_id, message_id)):
        raise Denied('任务引用无效。')
    row = conn.execute('SELECT t.*,l.owner_id,l.account_id FROM pb_tasks t '
                       'JOIN pb_leases l USING(lease_id) WHERE t.task_id=? AND t.lease_id=?',
                       (task_id, lease_id)).fetchone()
    if row is None or not conn.execute('SELECT 1 FROM pb_content WHERE account_id=? '
            'AND content_id=?', (row['account_id'], conversation_id)).fetchone():
        raise Denied('任务内容不属于当前账号。')
    if row['conversation_id'] and row['conversation_id'] != conversation_id:
        raise Denied('任务会话不可变。')
    if row['state'] == 'running' and row['kind'] == 'chat':
        conn.execute('UPDATE pb_tasks SET conversation_id=?,message_id=? WHERE task_id=?',
                     (conversation_id, message_id, task_id))
        # Task attribution remains; the retired homepage index is no longer written.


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


def history_on(conn, token, page=1):
    from .public_history import list_on
    return list_on(conn, _digest(token), page) if token else dict(items=[], total=0, page=1, pages=1)


def resume_target_on(conn, token, content_id):
    """Past personal shortcut or a shared conversation in a currently held account."""
    import re
    if not token or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', content_id):
        return None
    row = conn.execute('SELECT o.account_id,a.tier FROM pb_content p '
        'JOIN pb_owners o ON o.id=p.owner_id JOIN accounts a ON a.account_id=o.account_id '
        'WHERE p.content_id=? AND (o.visitor_hash=? OR EXISTS ('
        'SELECT 1 FROM pb_leases l WHERE l.visitor_hash=? AND l.account_id=p.account_id '
        'AND l.released_at IS NULL AND (l.activity_at>? OR EXISTS ('
        "SELECT 1 FROM pb_tasks t WHERE t.lease_id=l.lease_id AND t.state='running'))))",
        (content_id, _digest(token), _digest(token), clock.now() - IDLE_SECONDS)).fetchone()
    return dict(row) if row and row['tier'] in ('free', 'plus', 'pro') else None


def resume_on(conn, token, content_id, at, *, queue_enabled: bool = True, account_limit: int = DEFAULT_ACCOUNT_LIMIT):
    target = resume_target_on(conn, token, content_id)
    if target is None:
        raise Denied('当前浏览器身份无法打开这条历史。')
    held = conn.execute('SELECT lease_id,account_id FROM pb_leases WHERE visitor_hash=? AND tier=? '
        'AND released_at IS NULL', (_digest(token), target['tier'])).fetchone()
    if held and held['account_id'] != target['account_id']:
        if not release_on(conn, token, held['lease_id'], at):
            raise Denied('当前席位仍有任务，请完成后再继续原对话。')
    # The caller's write transaction rolls back the release when admission fails.
    return acquire_on(conn, token, target['tier'], at, account_id=target['account_id'], queue_enabled=queue_enabled, account_limit=account_limit)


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
