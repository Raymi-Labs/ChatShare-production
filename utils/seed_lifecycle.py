"""Transactional SaaS Seed freezing and capacity-checked reactivation.

SQLite is authoritative. All reads, the targeted write and subsequent memory
publication use one store write lock, with no nested DAO calls. A publication
failure raises StoreError after the DB commit; retry reconciles the memory entry
from persisted state. No transition deletes or reassigns conversation history.
Formal capacity counts active/holding seats and order claims, never trial bindings.

Two invariants this module owns, both about **when a seat comes back**:

  * A seat is released at the **entitlement boundary**, not on the cadence of a
    background sweep. Occupancy is derived from live entitlement on every
    decision, so a Seed that has left (lapsed plan) stops blocking the account
    the moment its right ends -- for shared capacity and exclusivity alike.
    Bindings are never rewritten to achieve this: the lapsed Seed keeps its
    `current_account` (its history stays reachable), it simply no longer counts.
  * Every allocation attempt and every refusal is counted by a **bounded reason
    code** in ``utils.antiban.guard`` (``denial_rate_by_reason``). Without the
    reason split, "the pool is empty" and "the pool has accounts but they are
    still counted as taken" are the same number on a panel.

**Lapsing is not releasing** (``ALGORITHM_POOL.md`` §5.1, decisions 6 and 7). A
subscription that ends opens a retention window of
1/3/6 days for the 7/30/90-day launch terms, during which the seat is ``holding``:
service stopped, data kept, and the account reserved so that a renewal returns the
user to it. The window is a **derived** value -- ``retention_days`` applied to the
period that just ended, recomputed on every decision and never stored -- so a
renewal is priced by the new period and nothing accumulates. A window of 0 days
(a 1-day plan) has no ``holding`` state at all: the edge is ``active -> frozen``,
which is why both halves of that edge live in this module.

What is deliberately **not** released here: a ban. This is the conservative side
of a trade, not a safety requirement -- a ban *does* sever routing.
``utils.entitlements.effective_tier`` returns ``""`` for any auth status other
than ``active``, so ``_seed_plan_types`` comes back empty, the hot path stops
reusing the binding, and ``route_seed`` refuses with ``auth_not_active``. A banned
peer cannot reach the account.

It nevertheless still counts as occupying, because ``_entitlement`` below reads
orders only and never consults the auth status -- so a banned peer with a live
order holds a seat until that order lapses. That is over-conservative rather than
unsafe: it can strand capacity, it never over-admits. Releasing on ban becomes
correct once the auth status joins this predicate.

Corrected 2026-09-14: an earlier revision of this note asserted that a ban did not
sever the routing identity at all, and that a banned user was likely still being
proxied to their account. That was false -- it missed ``entitlements.py``'s
non-active branch, which has been present since the initial commit. Independent
verification refuted it; the behaviour above was left unchanged, and only this
reasoning was corrected.
"""
from contextlib import closing
import json
import time

from utils import configs
from utils import store
from utils.entitlements import _order_window, _TIER_RANK
from utils.plans import (
    DENSITIES, DENSITY_LABEL, TIER_LABEL, TIERS, parse_plan_id, plan_detail,
)
from utils.store import StoreError


class LifecycleDenied(Exception):
    """An explicit transition denial; reason is an anonymous fixed code."""
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def _paid_orders(conn, email):
    """该邮箱的已支付订单（dict 行）。「已支付」只有这一个判据，两处调用共用。"""
    columns = tuple(store._ORDER_COLS.replace(' ', '').split(','))
    rows = conn.execute(
        'SELECT ' + ', '.join(columns) + ' FROM orders WHERE email=?', (email,)
    ).fetchall()
    return [dict(zip(columns, row)) for row in rows if row[4] == 'paid']


def _entitlement(conn, email, seed, now):
    paid = _paid_orders(conn, email)
    tier, density = '', 'shared'
    for order in paid:
        window = _order_window(order, conn=conn)
        if not window or window[2] <= now:
            continue
        detail = plan_detail(order['tier_id'], conn=conn)
        order_density = order.get('snapshot_density') or (detail['density'] if detail else 'shared')
        if _TIER_RANK.get(window[0], 0) > _TIER_RANK.get(tier, 0):
            tier, density = window[0], order_density
        elif window[0] == tier and order_density == 'solo':
            density = 'solo'
    if tier or paid:
        return tier, 'active', density
    grant = conn.execute(
        'SELECT tier, total, used FROM trial_grants WHERE email=? AND seed=?',
        (email, seed),
    ).fetchone()
    from utils import trial_window
    window = trial_window.get(conn, email, seed)
    eligible = trial_window.available(window, now, pending=True) if window is not None else bool(grant and grant[1] - grant[2] > 0)
    if grant and grant[0] == 'plus' and eligible:
        return 'plus', 'trial', 'shared'
    return '', '', 'shared'


# ---------------------------------------------------------------------------
# 保留期（§5.1）：到期不是释放
# ---------------------------------------------------------------------------

# 上限与比例同出一张表（§5.1 的对照表）。上限还与注销保留期共用
# （``utils.account_security``），15 天与云厂商同类值一致（阿里云 ECS / 腾讯云 CVM）：
# 席位在保留期内不能卖给别人，年付的裸公式 floor(365 / 7) = 52 天代价过高。
RETENTION_DAYS_MAX = 15
RETENTION_DAYS_PER_WEEK = 7


def retention_days(sub_days) -> int:
    """Trial-operation retention: 7/30/90-day offers retain seats 1/3/6 days.

    Other administrator-created terms retain the previous bounded formula.
    This is seat retention, independent of account-deletion retention.
    """
    try:
        days = int(sub_days or 0)
    except (TypeError, ValueError):
        days = 0
    if days < 0:
        days = 0
    return {7: 1, 30: 3, 90: 6}.get(days, min(days // RETENTION_DAYS_PER_WEEK, RETENTION_DAYS_MAX))


def _period_days(order, start, expires, paid_orders=(), *, conn=None):
    """一个付费周期的天数；窗口缺失或退化时返回 0。

    独立订单以行上的真实窗口为准（规格允许 90 / 365 天等尚无 SKU 的周期）。叠加
    续费是唯一例外：新单的 ``created_at`` 仍是下单时刻，但起算点是前一单到期日；
    如果同档前单恰好在「本单到期日 - SKU 时长」结束，就只取新 SKU 自身周期，
    不把提前购买或 holding 期间的等待时间累进保留期。
    """
    duration = order.get('duration_seconds')
    if type(duration) is int and duration > 0 and order.get('payment_time_source') is not None:
        return duration // 86400
    detail = plan_detail(order.get('tier_id') or '', conn=conn)
    if detail:
        period_start = expires - detail['days'] * 86400
        tier = detail['tier']
        for previous in paid_orders:
            if previous is order:
                continue
            window = _order_window(previous, conn=conn)
            if window and window[0] == tier and window[2] == period_start:
                return detail['days']
    if start <= 0 or expires <= start:
        return 0
    return (expires - start) // 86400


def _ended_period(conn, email, now):
    """最近一次**已经结束**的付费周期及同邮箱订单；没有则 None。

    保留期问的是「刚刚过去的那一期有多长」，所以取 ``expires_at`` 最大的已过期订单：
    不是所有订单里最长的那张，也不是各期之和。选错了就会把保留期变成一段随历史增长
    的权利 —— 不变量 3 说的正是这件事（派生值，按本期重算，不累积）。
    """
    paid_orders = _paid_orders(conn, email)
    ended = None
    for order in paid_orders:
        window = _order_window(order, conn=conn)
        if not window or window[2] > now:
            continue
        _tier, start, expires = window
        if ended is None or expires > ended[4]:
            detail = plan_detail(order['tier_id'], conn=conn)
            ended = (window[0], order.get('snapshot_density') or (detail['density'] if detail else 'shared'), order, start, expires)
    return None if ended is None else (*ended, paid_orders)


def _seat_state(conn, email, seed, now):
    """一个席位的完整相位：``(tier, density, status, holding_until)``。

      * ``tier`` 非空 —— 权益活着：``status`` 是 ``active`` / ``trial``，
        ``holding_until`` 为 0；
      * ``tier`` 为空而 ``holding_until > now`` —— **保留中**：服务停止、数据保留、
        席位仍占容量、可续费回到原账号（决策 7）。``density`` 取自刚刚结束的那一期：
        模式是席位的属性（§1），不会因为到期就悄悄降级成共享；
      * 两者皆无 —— 席位已释放。``holding_until`` 为 0 是唯一的「没有保留态」表示，
        保留期为 0 的情况也在其中（不变量 4：生效与已释放直接相连）。
    """
    tier, status, density = _entitlement(conn, email, seed, now)
    if tier:
        return tier, density, status, 0
    ended = _ended_period(conn, email, now)
    if ended is None:
        return '', density, '', 0
    _tier, lapsed_density, order, start, expires, paid_orders = ended
    days = retention_days(_period_days(order, start, expires, paid_orders, conn=conn))
    until = expires + days * 86400
    if days <= 0 or until <= now:
        return '', density, '', 0
    return '', lapsed_density, '', until


def holding_until(seed, now=None) -> int:
    """席位保留期结束时刻（unix 秒）；不在保留态时返回 0。

    与状态一样是**派生值**：到期时间 + 本期保留天数，每次重算、不落库（不变量 3）。
    用户侧「已到期，数据保留至 X 日」的文案读的就是它（``INTERFACE_DESIGN`` §1.2
    状态 9），而「保留期内席位不能给别人」用的是同一个判据 —— 展示与判定必须同源，
    否则页面上的日期和号池里的实际占用会各说各话。

    没有 ``user_auth`` 行（运营者 seed / 直传 token）返回 0：它们不在 SaaS 生命周期
    里。读失败抛 :class:`StoreError`：「没有保留期」与「读不到保留期」必须可分。
    """
    now = int(time.time()) if now is None else int(now)
    try:
        with closing(store._connect()) as conn:
            auth = conn.execute(
                'SELECT email FROM user_auth WHERE seed=?', (seed,)
            ).fetchone()
            if auth is None or not auth[0]:
                return 0
            return _seat_state(conn, auth[0], seed, now)[3]
    except Exception as exc:
        raise StoreError('Seed retention lookup unavailable') from exc


def _fleet_health():
    """The one account state machine. Lazy: fleet_health imports routing at import.

    Every caller must resolve this **before** taking ``store._WRITE_LOCK``
    (see ``_transition``): importing a module graph while holding that
    non-reentrant lock can deadlock if the graph itself writes to SQLite.
    """
    from utils import fleet_health
    return fleet_health


def _account_healthy(account, persisted_status, now):
    """Seat eligibility includes both durable health and transient admission state."""
    from utils.antiban import circuit, cooldown
    health = _fleet_health()
    return (health.resolve_account_status(account, persisted_status) == health.STATUS_HEALTHY
            and circuit.circuit_state(account) is circuit.CircuitState.CLOSED
            and cooldown.get_next_available(account) <= now)


def _account_occupancy(conn, account, seed, now):
    occupants = _account_occupants(conn, account, seed, now)
    return len(occupants), any(occupants.values())


def _account_occupants(conn, account, seed, now):
    """Count occupants that still hold a live seat on one account.

    Shared by the allocation predicate and pre-sale capacity_check so the
    two never grow a second formula (ALGORITHM_POOL invariant 6).
    """
    tokens = store.sibling_account_tokens(conn, account)
    placeholders = ', '.join('?' for _ in tokens)
    peers = conn.execute(
        "SELECT u.seed, a.email, u.status FROM users u LEFT JOIN user_auth a ON a.seed=u.seed "
        f"WHERE u.current_account IN ({placeholders}) "
        "AND (u.status IN ('active','trial','holding') "
        "OR (u.status='frozen' AND a.email IS NOT NULL)) AND u.seed!=?",
        (*tokens, seed),
    ).fetchall()
    from utils import seat_store
    account_ids = [row[0] for row in conn.execute(
        f'SELECT account_id FROM accounts WHERE token IN ({placeholders})', tokens).fetchall()]
    occupants = seat_store.occupants(conn, account_ids, seed, now)
    for peer_seed, email, stored_status in peers:
        if not email:
            if stored_status == 'trial':
                continue
            lease = store.deleted_seat_lease(conn, peer_seed, now)
            if lease and lease.get('expired'):
                continue
            occupants[peer_seed] = bool(lease and lease.get('density') == 'solo')
            continue
        old_tier = conn.execute('SELECT a.plan_type FROM users u JOIN accounts a '
                                'ON a.token=u.current_account WHERE u.seed=?', (peer_seed,)).fetchone()
        if old_tier and seat_store.for_user_tier(conn, email, old_tier[0]) is not None:
            continue  # Explicit Seat owns this tier, including its released state.
        peer_tier, peer_density, peer_status, peer_holding = _seat_state(
            conn, email, peer_seed, now)
        if peer_holding or (stored_status != 'frozen' and peer_tier and peer_status != 'trial'):
            occupants[peer_seed] = occupants.get(peer_seed, False) or peer_density == 'solo'
    # A paid but not yet allocated order keeps its reservation. Once the binding
    # transaction commits, the real seat takes over, without a release gap.
    rows = conn.execute(
        "SELECT m.value, o.status, o.created_at, o.expires_at, o.tier_id, "
        "o.email, a.seed, u.current_account, u.status, o.order_id FROM meta m "
        "JOIN orders o ON m.key=? || o.order_id "
        "LEFT JOIN user_auth a ON a.email=o.email LEFT JOIN users u ON u.seed=a.seed "
        "WHERE o.status IN ('pending','paid')", (_RESERVATION_PREFIX,),
    ).fetchall()
    for raw, state, created, expires, plan_id, email, owner_seed, bound, stored_status, order_id in rows:
        reservation = json.loads(raw)
        if reservation['account'] not in tokens or (seed and owner_seed == seed):
            continue
        if state == 'pending':
            if now - created >= configs.order_pending_ttl:
                continue
        else:
            from utils.catalog_store import order_terms
            detail = order_terms(conn, order_id)
            if detail and seat_store.has_delivery(conn, email, detail['tier'], now):
                continue
            paid_orders = _paid_orders(conn, email)
            order = next(item for item in paid_orders if item['order_id'] == order_id)
            window = _order_window(order, conn=conn)
            if not detail or not window:
                continue
            until = window[2] + retention_days(_period_days(order, window[1], window[2], paid_orders, conn=conn)) * 86400
            if now >= until:
                continue
            if bound and stored_status in ('active', 'trial', 'holding'):
                bound_tier, _density, _status, holding = _seat_state(conn, email, owner_seed, now)
                account_row = conn.execute('SELECT plan_type FROM accounts WHERE token=?', (bound,)).fetchone()
                if account_row and account_row[0] == detail['tier'] and (bound_tier or holding):
                    continue
        identity = owner_seed or 'email:' + email
        occupants[identity] = occupants.get(identity, False) or reservation['density'] == 'solo'
    return occupants


def _account_has_open_trial(conn, account):
    """Execution dependencies block solo sale, not reserved-but-copied results."""
    tokens = store.sibling_account_tokens(conn, account)
    placeholders = ', '.join('?' for _ in tokens)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='usage_details'").fetchone():
        from utils import test_access, promotions
        EIDS = (*test_access.EIDS, *promotions.EIDS)
        test_ids = ', '.join('?' for _ in EIDS)
        if conn.execute('SELECT 1 FROM usage_details d JOIN accounts a ON a.account_id=d.account_id '
                        f'WHERE a.token IN ({placeholders}) AND d.entitlement_id IN ({test_ids}) '
                        "AND d.outcome='processing' LIMIT 1", (*tokens, *EIDS)).fetchone():
            return True
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='experience_tasks'").fetchone()
    if exists:
        if conn.execute(
                'SELECT 1 FROM experience_tasks t JOIN accounts a ON a.account_id=t.account_id '
                f'WHERE t.depends_on_account=1 AND a.token IN ({placeholders}) LIMIT 1', tokens).fetchone():
            return True
        return conn.execute(
            'SELECT 1 FROM trial_reservations r JOIN users u ON u.seed=r.seed '
            f"WHERE r.status='reserved' AND u.current_account IN ({placeholders}) "
            'AND NOT EXISTS (SELECT 1 FROM experience_tasks t WHERE t.reservation_id=r.res_id) LIMIT 1',
            tokens).fetchone() is not None
    return conn.execute(
        "SELECT 1 FROM trial_reservations r JOIN users u ON u.seed=r.seed "
        f"WHERE r.status='reserved' AND u.current_account IN ({placeholders}) LIMIT 1",
        tokens,
    ).fetchone() is not None


_RESERVATION_PREFIX = 'checkout.capacity.v1:'


def allocation_candidates(conn, tier, density, capacity, seed, now, *, preferred=(), excluded=(), renewal_token=None):
    """One ranking for checkout, first delivery and operator-confirmed switching."""
    candidates = []
    seen = set()
    with store.account_identity_snapshot(conn):
        rows = conn.execute('SELECT token,account_id FROM accounts WHERE plan_type=? ORDER BY token', (tier,)).fetchall()
        for token, aid in rows:
            siblings = store.sibling_account_tokens(conn, token)
            identity = siblings[0]
            if identity in seen or set(siblings).intersection(excluded):
                continue
            if capacity <= 0 or (token != renewal_token and not store.account_accepts_new(conn, token)):
                continue
            if _candidate_denial(conn, token, tier, seed, capacity, density, now, vehicle_size=capacity,
                                 renewal=token == renewal_token) is not None:
                continue
            seen.add(identity)
            count = _account_occupancy(conn, token, '', now)[0]
            candidates.append((token, aid, count))
        candidates.sort(key=lambda r: (r[0] not in preferred, r[2], r[1]))
    return [(token, aid) for token, aid, _ in candidates]


def move_order_reservations(conn, old_token, new_token):
    """Move seat claims in the same transaction as an identity-preserving rotation."""
    for key, raw in conn.execute('SELECT key,value FROM meta WHERE key LIKE ?',
                                 (_RESERVATION_PREFIX + '%',)).fetchall():
        value = json.loads(raw)
        if value['account'] == old_token:
            value['account'] = new_token
            conn.execute('UPDATE meta SET value=? WHERE key=?', (json.dumps(value), key))


def reserve_order_capacity(conn, order_id, email, plan_id, now):
    """Reserve under the caller's BEGIN IMMEDIATE, using the routing predicate.

    No commit here: creation of the order and its reservation must be atomic.
    The meta record is inert when its order is cancelled/expired; reads never
    write, and pending TTL is applied without depending on a cleanup worker.
    """
    from utils import catalog_store
    detail = catalog_store.order_terms(conn, order_id) or plan_detail(plan_id, conn=conn)
    if not detail or detail.get('listed') is False:
        raise store.OrderCapacityError('invalid_plan')
    row = conn.execute('SELECT seed FROM user_auth WHERE email=?', (email,)).fetchone()
    seed = row[0] if row else ''
    capacity = detail['seat_count']
    if capacity < 1:
        raise store.OrderCapacityError('unconfigured')
    # The same tier is one entitlement. Pending purchases and paid retention
    # may not silently promise a different vehicle, even if another car is free.
    prior_orders = [store._order_row_to_dict(row) for row in conn.execute(
        'SELECT ' + store._ORDER_COLS + " FROM orders WHERE email=? AND order_id!=? AND status IN ('pending','paid')",
        (email, order_id))]
    for previous_order in prior_orders:
        previous = catalog_store.order_terms(conn, previous_order['order_id'])
        if not previous or previous['tier'] != detail['tier']:
            continue
        if previous_order['status'] == 'pending':
            live = now - previous_order['created_at'] < configs.order_pending_ttl
        else:
            window = _order_window(previous_order, conn=conn)
            live = bool(window and now < window[2] + retention_days(
                _period_days(previous_order, window[1], window[2], prior_orders, conn=conn)) * 86400)
        if live and (previous['seat_count'] != capacity or previous['density'] != detail['density']):
            raise store.OrderCapacityError('renewal_vehicle_change')
    current = conn.execute('SELECT current_account FROM users WHERE seed=?', (seed,)).fetchone()
    accounts = [r[0] for r in conn.execute('SELECT token FROM accounts WHERE plan_type=? ORDER BY token',
                                         (detail['tier'],)).fetchall()]
    from utils import seat_store
    delivered = seat_store.for_user_tier(conn, email, detail['tier'])
    if delivered and seat_store.retained(conn, delivered, email, detail['tier'], now):
        previous = catalog_store.order_terms(conn, delivered.source_order_id)
        if previous and (previous['seat_count'] != capacity or previous['density'] != detail['density']):
            raise store.OrderCapacityError('renewal_vehicle_change')
        token = conn.execute('SELECT token FROM accounts WHERE account_id=?', (delivered.account_id,)).fetchone()
        current = token
    if current and current[0] in accounts:
        accounts.remove(current[0])
        accounts.insert(0, current[0])
    ranked = allocation_candidates(conn, detail['tier'], detail['density'], capacity, seed, now,
                                   preferred=(current[0],) if current else (),
                                   renewal_token=current[0] if current and delivered and seat_store.retained(conn, delivered, email, detail['tier'], now) else None)
    for account, _aid in ranked:
        if _candidate_denial(conn, account, detail['tier'], seed, capacity, detail['density'], now, vehicle_size=capacity,
                             renewal=bool(delivered and current and account == current[0] and seat_store.retained(conn, delivered, email, detail['tier'], now))) is None:
            catalog_store.bind_vehicle(conn, account, capacity)
            conn.execute('INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                         (_RESERVATION_PREFIX + order_id, json.dumps({'account': account, 'density': detail['density'], 'seat_count': capacity})))
            return
    # Payment may proceed without an inventory claim. Delivery retries keep the
    # entitlement pending until real paid-pool capacity becomes available.
    conn.execute('DELETE FROM meta WHERE key=?', (_RESERVATION_PREFIX + order_id,))
    return None


def reserve_pending_order(order_id, now=None):
    """Atomically (re)check a resume, including legacy orders without a claim."""
    now = int(time.time()) if now is None else int(now)
    _fleet_health()
    with store._WRITE_LOCK, closing(store._connect()) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            row = conn.execute('SELECT email,tier_id,status,created_at FROM orders WHERE order_id=?', (order_id,)).fetchone()
            if not row or row[2] != 'pending' or now - row[3] >= configs.order_pending_ttl:
                raise store.OrderCapacityError('order_ended')
            reserve_order_capacity(conn, order_id, row[0], row[1], now)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def _candidate_denial(conn, account, tier, seed, capacity, density, now, *, trial=False, vehicle_size=None, renewal=False):
    row = conn.execute('SELECT plan_type, status, account_id FROM accounts WHERE token=?', (account,)).fetchone()
    if row is None:
        return 'account_unknown'
    # One state machine for the panel and the routing gate: circuit/persisted dead,
    # manual disable, degraded, error-listed and unproven rows are all non-routable
    # here, exactly as the operator view reports them.
    if not _account_healthy(account, row[1], now):
        return 'account_not_healthy'
    if row[0] != tier:
        return 'cross_tier'
    from utils import promotion_pool
    if not trial and promotion_pool.purpose(conn, row[2]) != 'paid':
        return 'benefits_pool'
    existing = conn.execute('SELECT current_account FROM users WHERE seed=?', (seed,)).fetchone()
    if (trial or not (renewal or (existing and existing[0] == account))) and not store.account_accepts_new(conn, account):
        return 'account_paused'
    occupying, solo_occupant = _account_occupancy(conn, account, '' if trial else seed, now)
    if trial:
        return 'exclusive_conflict' if solo_occupant else None

    # 独享的判据是「独占」，不是「容量」。同一个账号上还有别的存活绑定，它就不再是
    # 可独享的账号 —— 这与「名额用完」是两回事，运维和用户要采取的动作也不同：
    # 前者要么等别人到期、要么加号，后者只需要重试。
    #
    # 旧顺序先判 len(peers) >= capacity（独享的 capacity 恰好是 1），于是所有
    # 「这个号别人在用」都被报成 capacity_exceeded，用户看到「当前套餐的账号已满，
    # 请稍后重试」—— 而重试改变不了别人还在用同一个号的事实。
    if solo_occupant or (density == 'solo' and (occupying or _account_has_open_trial(conn, account))):
        return 'exclusive_conflict'
    from utils import catalog_store
    promised = catalog_store.vehicle_size(conn, account, now)
    if promised is not None and vehicle_size is not None and promised != vehicle_size:
        return 'vehicle_size_conflict'
    if promised is not None and promised > 0:
        capacity = min(capacity, promised)
    if density != 'solo' and occupying >= capacity:
        # 共享的判据仍然是「这个账号上有几个存活的人 vs 容量」——与独享的「是不是
        # 已经有人在用」是同一个问题的两个问法，两个口径都保留。变的是这个**数**
        # 从哪儿来：以前数的是绑定行数（``len(peers)``），于是判据挂在回收节奏上，
        # 一个刚离开的用户会在 ``freeze_expired_seeds`` 扫到之前一直算「已占用」
        # （上限一个扫描周期，实测 60s，且扫描出错时会更长）。现在数的是**仍然持有
        # 存活权益**的人数，席位在权益边界那一刻就回到候选池，不依赖任何后台任务
        # 跑没跑、跑得成不成功。
        #
        # 这正是独享那半已经改过的同一条理由（见 ``occupying`` 的注释）：把正确性
        # 挂在时序上是错的。共享那半当时没跟着改，于是同一个缺陷在两个档位上留下了
        # 两种表现——独享分得出去、共享分不出去，而号池里的空号是同一个。
        #
        # 方向上是安全的：``occupying`` 只统计**能证明自己还活着**的 peer，无法解析
        # 身份的 peer 依旧按「仍被占用」处理（保守），且 ``occupying <= len(peers)``
        # 恒成立——判据只会更容易放行一个**已经离开**的人腾出来的位置，不会让两个
        # 仍在活动的人共用超出容量的名额。
        return 'capacity_exceeded'
    return None


def _publish(seed, row, history):
    from utils import globals
    existing = globals.seed_map.get(seed)
    entry = dict(existing) if isinstance(existing, dict) else {}
    entry.update(status=row[0], token=row[1] or '', plan_type=row[2], conversations=history)
    globals.seed_map[seed] = entry


_seat_denial_sink = None


def _seat_denials():
    """席位拒绝计数的惰性句柄（``utils.antiban.guard`` 里的有界表 + 计数器）。

    与 :func:`_fleet_health` 同一条纪律：模块图必须在 ``store._WRITE_LOCK`` **之前**
    解析完，因为那把锁不可重入，事务内的首次导入可能死锁。这里的调用点全在锁外
    （见 :func:`_transition` 的 ``except`` 分支），因此不会走进那个陷阱。

    计数放在 guard 里而不是本模块：拒绝原因的分类表、零填充纪律与
    ``denial_rate_by_reason`` 快照只有一套，两份会漂移。
    """
    global _seat_denial_sink
    if _seat_denial_sink is None:
        from utils.antiban import guard
        _seat_denial_sink = guard
    return _seat_denial_sink


def _transition(seed, candidate=None, capacity=None, now=None, *, route=False, force_switch=False):
    """席位分配的唯一入口：先记一次尝试，拒绝时记一次原因，然后原样抛出。

    **分配结果不受影响**——本包装只加计数，不改任何判定。计数覆盖的是「一次
    Seed 分配尝试」，因此只在 ``activating`` 时记：``freeze_if_expired`` 走同一
    函数但不分配席位，把它算进分母会让拒绝比率失去意义。

    失败原因对表外值保持可诊断：计数键收敛到有界枚举，原值仍写进日志。
    """
    activating = route or candidate is not None
    guard = _seat_denials() if activating else None
    if guard is not None:
        # 预热点：只在第一次真正支付导入成本，之后的调用是模块级命中。
        guard.record_seat_attempt()
    try:
        return _transition_impl(seed, candidate, capacity, now,
                                route=route, force_switch=force_switch)
    except (LifecycleDenied, StoreError) as exc:
        if guard is not None:
            # 原因码本身就是固定匿名词表（不含账号、邮箱、token），所以可以原样
            # 落日志；表外的值只在这里出现，计数键依旧被归一到 unclassified。
            reason = getattr(exc, 'reason', '') or 'store_error'
            if reason not in guard.SEAT_DENIAL_CLASSES:
                from utils.Logger import logger
                logger.warning(f'[lifecycle] seat denial with unregistered reason: {reason}')
            guard.record_seat_denial(reason)
        raise


def _transition_impl(seed, candidate=None, capacity=None, now=None, *, route=False, force_switch=False):
    if not isinstance(seed, str) or not seed:
        raise LifecycleDenied('invalid_args')
    if candidate is not None and (
        not isinstance(candidate, str) or not candidate
        or type(capacity) is not int or capacity < 1
    ):
        raise LifecycleDenied('invalid_args')
    if route and (type(capacity) is not int or capacity < 0):
        raise LifecycleDenied('capacity_unconfigured')
    activating = route or candidate is not None
    now = int(time.time()) if now is None else int(now)
    # Prewarm the state-machine import outside the write lock; the lock is not
    # reentrant, so a first-import inside the transaction can deadlock.
    _fleet_health()
    try:
        with store._WRITE_LOCK, closing(store._connect()) as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                auth = conn.execute('SELECT email, status FROM user_auth WHERE seed=?', (seed,)).fetchone()
                if auth is None:
                    raise LifecycleDenied('operator_seed')
                row = conn.execute(
                    'SELECT status, current_account, plan_type FROM users WHERE seed=?', (seed,)
                ).fetchone()
                if row is None:
                    raise StoreError('Seed state unavailable')
                status, account, plan = row
                if activating and auth[1] != 'active':
                    raise LifecycleDenied('auth_not_active')
                tier, density, new_status, holding = (
                    _seat_state(conn, auth[0], seed, now)
                    if auth[1] == 'active' else ('', 'shared', '', 0)
                )
                if not activating:
                    if auth[1] == 'active' and not tier:
                        # 到期 → 保留中（保留期 > 0）或直接已释放（保留期 = 0）。
                        # 两者都不是「激活」：服务都是停的，区别在这张席位还算不算
                        # 占着 —— 保留期内它占容量，因此别人拿不走（不变量 2）。
                        status = 'holding' if holding else 'frozen'
                else:
                    if not tier:
                        raise LifecycleDenied('no_entitlement')
                    # Original first, then caller-supplied same-tier alternative.
                    if route:
                        capacity = 1 if density == 'solo' else capacity
                        if capacity < 1 and new_status != 'trial':
                            raise LifecycleDenied('capacity_unconfigured')
                        # Fill existing eligible accounts before opening an empty
                        # one, within the explicit bound. Original stays first.
                        # 排序只影响**多个候选都合格时谁胜出**：下面的循环会依次
                        # 尝试所有候选，不合格的跳过，因此它不改变「能不能分到号」。
                        # 独享不受此顺序影响 —— 对独享合格的候选本来就只可能是空号。
                        pool = [r[0] for r in conn.execute(
                            "SELECT a.token FROM accounts a LEFT JOIN users u "
                            "ON u.current_account=a.token AND u.status IN ('active','trial') "
                            "WHERE a.plan_type=? AND a.status='healthy' GROUP BY a.token "
                            "ORDER BY COUNT(u.seed) DESC, a.token", (tier,),
                        ).fetchall()]
                        if new_status == 'trial':
                            from utils import trial_window
                            pool = [token for _, token in trial_window.candidates(conn, tier, now)]
                        candidates = ([a for a in pool if a != account] if force_switch
                                      else list(dict.fromkeys(a for a in [account, *pool] if a)))
                    else:
                        candidates = list(dict.fromkeys(a for a in (account, candidate) if a))
                    # Open trial work remains associated with its original binding.
                    # Moving it would silently move the solo-sale lock to another
                    # account because reservations currently carry only the seed.
                    if account and conn.execute(
                        "SELECT 1 FROM trial_reservations WHERE seed=? AND status='reserved' LIMIT 1",
                        (seed,),
                    ).fetchone():
                        candidates = [account] if not force_switch else []
                    # Route candidates come from the tier pool, so an exhausted pool is
                    # denied as such instead of borrowing the "unknown account" code:
                    # the two failures need different operator responses.
                    vehicle_promise = None
                    if new_status != 'trial':
                        from utils import catalog_store
                        promises = [catalog_store.order_terms(conn, order['order_id'])
                                    for order in _paid_orders(conn, auth[0])
                                    if _order_window(order, conn=conn) and _order_window(order, conn=conn)[0] == tier
                                    and _order_window(order, conn=conn)[2] > now]
                        sizes = {item['seat_count'] for item in promises if item and item['seat_count'] > 0}
                        if len(sizes) > 1:
                            raise LifecycleDenied('vehicle_size_conflict')
                        if sizes:
                            vehicle_promise = sizes.pop()
                            capacity = min(capacity, vehicle_promise)
                    if new_status == 'trial':
                        # Explicit candidates and an old seed binding must obey
                        # the same pool split as automatic trial selection.
                        from utils import promotion_pool
                        candidates = [token for token in candidates if (aid := conn.execute(
                            'SELECT account_id FROM accounts WHERE token=?', (token,)).fetchone())
                            and promotion_pool.purpose(conn, aid[0]) == 'benefits']
                    reason = 'no_healthy_candidate' if route else 'account_unknown'
                    for target in candidates:
                        reason = _candidate_denial(conn, target, tier, seed, capacity, density, now,
                                                   trial=new_status == 'trial', vehicle_size=vehicle_promise)
                        if reason is None:
                            if vehicle_promise is not None:
                                catalog_store.bind_vehicle(conn, target, vehicle_promise)
                            account, status, plan = target, new_status, tier
                            break
                    else:
                        raise LifecycleDenied(reason)
                if (status, account, plan) != row:
                    result = conn.execute(
                        'UPDATE users SET status=?, current_account=?, plan_type=?, updated_at=? WHERE seed=?',
                        (status, account, plan, now, seed),
                    )
                    if result.rowcount != 1:
                        raise StoreError('Seed transition did not persist')
                if activating:
                    # The real binding takes over paid claims in this very
                    # transaction; pending renewals still reserve their terms.
                    for paid_id, paid_plan in conn.execute(
                        "SELECT order_id,tier_id FROM orders WHERE email=? AND status='paid'", (auth[0],)
                    ).fetchall():
                        detail = plan_detail(paid_plan, conn=conn)
                        if detail and detail['tier'] == plan:
                            conn.execute('DELETE FROM meta WHERE key=?', (_RESERVATION_PREFIX + paid_id,))
                history = [r[0] for r in conn.execute(
                    'SELECT conv_id FROM conversations WHERE seed=? ORDER BY update_time DESC, rowid DESC',
                    (seed,),
                ).fetchall()]
                conn.execute('COMMIT')
                # Still under the write lock. Failure is explicit; the committed
                # DB state is retained and an idempotent retry republishes it.
                _publish(seed, (status, account, plan), history)
                return status, plan, account
            except BaseException:
                if conn.in_transaction:
                    conn.execute('ROLLBACK')
                raise
    except (LifecycleDenied, StoreError):
        raise
    except Exception as exc:
        raise StoreError('Seed lifecycle persistence or publication unavailable') from exc


def freeze_if_expired(seed, now=None):
    """Reconcile a lapsed SaaS entitlement; never unfreeze a renewed Seed implicitly.

    Returns the committed status: ``active``/``trial`` while entitlement lives,
    ``holding`` while the seat is inside its retention window, ``frozen`` once it
    has been released. This runs on the request path (``tiers.enforce_tier``,
    ``chatgpt.authorization``), so it is also what turns a lapsed seat into
    ``holding`` without waiting for the sweep.
    """
    return _transition(seed, now=now)[0]


def activate_seed(seed, candidate_account, max_active_seeds, now=None):
    """Prefer original healthy same-tier capacity; fall back only to the candidate.

    Returns (status, tier). LifecycleDenied leaves the binding and status
    unchanged. StoreError may follow a committed DB write if memory publication
    fails; an idempotent retry reconciles it. Operator Seeds are outside this
    SaaS lifecycle.
    """
    if candidate_account is None:
        # 这个拒绝发生在进入 _transition 之前，计数要在这里补上：分母与原因都必须
        # 覆盖「一次分配尝试被拒」的全部路径，否则比率会被低估且原因分布有偏。
        guard = _seat_denials()
        guard.record_seat_attempt()
        guard.record_seat_denial('invalid_args')
        raise LifecycleDenied('invalid_args')
    return _transition(seed, candidate_account, max_active_seeds, now)[:2]


def route_seed(seed, max_shared_seeds, *, force_switch=False, now=None):
    """Select and activate atomically, returning the committed account.

    Shared capacity must be configured; trial ignores that limit and solo has one seat.
    Forced switching excludes the original. Denial never rewrites its history.
    """
    return _transition(seed, capacity=max_shared_seeds, now=now,
                       route=True, force_switch=force_switch)[2]


# 席位的相位枚举（``users.status`` 的取值域）。容量判据只认这四个 + 表外的 other：
# 键集合固定，面板上「从 0 变 N」与「键不存在」才是两种不同的画面。
_SEAT_PHASES = ("active", "trial", "holding", "frozen")



_CAPACITY_DENIALS_META = 'capacity_denials'
_CAPACITY_DENIALS_LIMIT = 50


def _sku_label(tier, density):
    return '%s %s' % (TIER_LABEL.get(tier, tier), DENSITY_LABEL.get(density, density))


def _shared_capacity_per_account():
    return int(getattr(configs, 'max_shared_seeds_per_account', 0) or 0)


def _sku_capacity_on_conn(conn, tier, density, now, seed='', seat_count=None):
    """Apply _candidate_denial to every healthy same-tier account.

    Returns used / capacity / vacant / ok / reason without a second formula.
    A renewal seed is excluded from occupancy the same way routing excludes it.
    """
    per_account = _shared_capacity_per_account() if seat_count is None else seat_count
    seed = seed or ''
    if density == 'shared' and per_account < 1:
        return {
            'ok': False, 'reason': 'unconfigured', 'used': 0, 'capacity': 0,
            'vacant': 0, 'accounts': 0, 'healthy': 0,
            'label': _sku_label(tier, density) + '未配置',
        }
    capacity = 1 if density == 'solo' else per_account
    _fleet_health()
    rows = conn.execute(
        "SELECT token, plan_type, status FROM accounts WHERE plan_type=?",
        (tier,),
    ).fetchall()
    from utils import promotion_pool
    seen = set()
    identities = set()
    healthy = 0
    used = 0
    vacant = 0
    last_reason = 'no_healthy_candidate'
    for token, plan_type, status in rows:
        account_id = conn.execute('SELECT account_id FROM accounts WHERE token=?', (token,)).fetchone()[0]
        if promotion_pool.purpose(conn, account_id) != 'paid':
            continue
        siblings = tuple(store.sibling_account_tokens(conn, token))
        key = siblings[0] if siblings else token
        identities.add(key)
        if key in seen:
            continue
        reason = _candidate_denial(conn, token, tier, seed, capacity, density, now, vehicle_size=seat_count)
        occupying, _solo = _account_occupancy(conn, token, seed, now)
        if reason in {'account_not_healthy', 'account_unknown', 'cross_tier', 'memory_policy_unverified', 'vehicle_size_conflict'}:
            last_reason = reason
            continue
        seen.add(key)
        healthy += 1
        if density == 'solo':
            used += 1 if occupying else 0
            if reason is None:
                vacant += 1
            else:
                last_reason = reason
        else:
            used += occupying
            if reason is None:
                vacant += max(capacity - occupying, 0)
            else:
                last_reason = reason
    sku_capacity = healthy * capacity
    if vacant > 0:
        return {
            'ok': True, 'reason': '', 'used': used, 'capacity': sku_capacity,
            'vacant': vacant, 'accounts': len(identities), 'healthy': healthy,
            'label': _sku_label(tier, density),
        }
    if healthy == 0:
        reason = 'sold_out'
        label = _sku_label(tier, density) + '暂时售罄'
        return {
            'ok': False, 'reason': reason, 'used': used, 'capacity': 0,
            'vacant': 0, 'accounts': len(identities), 'healthy': 0, 'label': label,
        }
    label = _sku_label(tier, density) + '暂时售罄'
    return {
        'ok': False, 'reason': 'sold_out', 'used': used, 'capacity': sku_capacity,
        'vacant': 0, 'accounts': len(identities), 'healthy': healthy, 'label': label,
    }


def capacity_check(tier, density, now=None, seed='', seat_count=None):
    """Pre-sale check for one SKU. Same occupying/solo logic as routing."""
    if tier not in TIERS or density not in DENSITIES:
        return {
            'ok': False, 'reason': 'invalid_args', 'used': 0, 'capacity': 0,
            'vacant': 0, 'accounts': 0, 'healthy': 0, 'label': '',
        }
    ts = int(time.time()) if now is None else int(now)
    try:
        with closing(store._connect()) as conn:
            return _sku_capacity_on_conn(conn, tier, density, ts, seed=seed or '', seat_count=seat_count)
    except Exception as exc:
        raise StoreError('Capacity check unavailable') from exc


def record_capacity_denial(tier, density, reason, now=None):
    ts = int(time.time()) if now is None else int(now)
    entry = {
        'ts': ts, 'tier': tier, 'density': density,
        'reason': reason or 'sold_out',
    }
    raw = store.get_meta(_CAPACITY_DENIALS_META) or '[]'
    try:
        rows = json.loads(raw)
        if not isinstance(rows, list):
            rows = []
    except Exception:
        rows = []
    rows.insert(0, entry)
    rows = rows[:_CAPACITY_DENIALS_LIMIT]
    store.set_meta(_CAPACITY_DENIALS_META, json.dumps(rows))
    return entry


def list_capacity_denials(limit=50):
    raw = store.get_meta(_CAPACITY_DENIALS_META) or '[]'
    try:
        rows = json.loads(raw)
        if not isinstance(rows, list):
            rows = []
    except Exception:
        rows = []
    out = []
    for row in rows[: max(1, int(limit or _CAPACITY_DENIALS_LIMIT))]:
        if not isinstance(row, dict):
            continue
        out.append({
            'ts': int(row.get('ts') or 0),
            'tier': str(row.get('tier') or ''),
            'density': str(row.get('density') or ''),
            'reason': str(row.get('reason') or ''),
        })
    return out

def snapshot_seat_occupancy(now=None):
    """席位占用的全局只读快照（``INTERFACE_DESIGN.md`` §7 / §4.5 的容量口径）。

    ::

        {
          "seats":    {"active": N, "trial": N, "holding": N, "frozen": N, "other": N, "total": N},
          "occupied": N,   # 占容量的席位数 = active + holding
          "capacity": N,   # 可售席位上限 = 健康且 Memory 合格账号数 × 每号共享上限（0 = 未配置）
          "accounts": {"healthy": N, "total": N},
          "shared_capacity_per_account": N,
          "by_tier":  {"plus": {...}, ...},   # 各档的相位分布
          "generated_at": ts,
        }

    ``occupied`` 把 ``holding`` 算进去，这不是近似：保留期内的席位**占容量**
    （``ALGORITHM_POOL.md`` §5.1 不变量 2），它到期了但位置还留给会回来续费的人。
    漏掉它，容量页会报出比真实可售量更大的数。

    ``capacity`` 是**可售上限**，不是已售量；两者相减才是剩下能卖的（§4.5 的
    「2/8」左边那一个数）。共享容量未配置（0）时上限为 0 而不是无限——下单侧是
    fail-closed 的，容量页必须说同一个数。按档位 × 密度的完整矩阵属于容量页
    （W6-I），这里只给得出可验证的总量与分档分布。

    **只读**：即时推导注册用户的席位相位，并按账号身份去重；不建行、不改状态、不触发后台任务。
    """
    ts = int(time.time()) if now is None else int(now)
    try:
        with closing(store._connect()) as conn:
            seat_rows = []
            from utils import seat_store
            for eid, email, tier in conn.execute(
                'SELECT e.entitlement_id,a.email,e.tier FROM entitlement_seats s '
                'JOIN user_entitlements e ON e.entitlement_id=s.entitlement_id '
                'JOIN user_auth a ON a.user_id=e.user_id'
            ).fetchall():
                seat = seat_store.get(conn, eid)
                source = seat_store.reservation_source(conn, seat, email, tier, ts)
                if source is not None:
                    expiry = seat_store.source_details(conn, source)[0][2]
                    seat_rows.append((tier, 'active' if expiry > ts else 'holding', 1))
            for tier, status, seed, email in conn.execute(
                'SELECT u.plan_type,u.status,u.seed,a.email FROM users u '
                'LEFT JOIN user_auth a ON a.seed=u.seed'
            ).fetchall():
                if email and seat_store.for_user_tier(conn, email, tier) is not None:
                    continue
                if email and status in (*_SEAT_PHASES,):
                    live_tier, _, live_status, holding = _seat_state(conn, email, seed, ts)
                    if holding:
                        status = 'holding'
                    elif status != 'frozen' and live_tier:
                        status = live_status
                    else:
                        status = 'frozen'
                seat_rows.append((tier, status, 1))
            identities, healthy_identities, qualified_identities = set(), set(), set()
            from utils import promotion_pool
            for token, status, account_id in conn.execute('SELECT token,status,account_id FROM accounts').fetchall():
                siblings = store.sibling_account_tokens(conn, token)
                identity = siblings[0] if siblings else token
                identities.add(identity)
                if _account_healthy(token, status, ts):
                    healthy_identities.add(identity)
                    if promotion_pool.purpose(conn, account_id) == 'paid':
                        qualified_identities.add(identity)
    except Exception as exc:
        # 「没有席位」与「读不到席位」必须可分（§3.11 空状态三准则之一）
        raise StoreError('Seat occupancy lookup unavailable') from exc

    seats = {phase: 0 for phase in _SEAT_PHASES}
    seats["other"] = 0
    by_tier = {}
    for plan_type, status, count in seat_rows:
        tier = str(plan_type or "")
        bucket = by_tier.setdefault(tier, {phase: 0 for phase in (*_SEAT_PHASES, "other")})
        phase = status if status in _SEAT_PHASES else "other"
        seats[phase] += int(count)
        bucket[phase] += int(count)
    seats["total"] = sum(
        seats[phase] for phase in (*_SEAT_PHASES, "other")
    )

    healthy = len(healthy_identities)
    total_accounts = len(identities)
    per_account = int(getattr(configs, 'max_shared_seeds_per_account', 0) or 0)

    by_sku = {}
    try:
        with closing(store._connect()) as conn:
            for sku_tier in TIERS:
                by_sku[sku_tier] = {}
                for sku_density in DENSITIES:
                    by_sku[sku_tier][sku_density] = _sku_capacity_on_conn(
                        conn, sku_tier, sku_density, ts, seed='')
    except Exception as exc:
        raise StoreError('Seat occupancy lookup unavailable') from exc

    return {
        "seats": seats,
        "occupied": seats["active"] + seats["holding"],
        "capacity": len(qualified_identities) * per_account,
        "accounts": {"healthy": healthy, "total": total_accounts},
        "shared_capacity_per_account": per_account,
        "by_tier": {tier: value for tier, value in sorted(by_tier.items())},
        "by_sku": by_sku,
        "generated_at": ts,
    }


def freeze_expired_seeds(now=None):
    """Reconcile idle registered Seeds; one failed Seed does not stop the scan.

    Each Seed is rechecked inside its transaction, so a renewal during the scan
    is not frozen using stale order data. This never activates a frozen Seed.

    The summary keeps its three keys, and ``frozen`` counts every Seed the scan
    moved out of live service -- ``holding`` included: the two differ in whether
    the seat is still reserved for its owner, not in whether it stopped serving.
    """
    from utils.Logger import logger
    now = int(time.time()) if now is None else int(now)
    try:
        with closing(store._connect()) as conn:
            rows = conn.execute(
                "SELECT a.seed, u.seed IS NULL FROM user_auth a LEFT JOIN users u ON u.seed=a.seed "
                "WHERE a.status='active' AND a.seed IS NOT NULL"
            ).fetchall()
    except Exception as exc:
        raise StoreError('Seed expiry scan unavailable') from exc
    result = {'checked': 0, 'frozen': 0, 'errors': 0}
    for seed, missing_user in rows:
        try:
            if missing_user:
                # Repair only during startup/scheduled reconciliation. Direct
                # activation remains fail-closed when its durable state is
                # absent. Recovered rows start frozen and cannot receive work
                # until a normal route transition revalidates all constraints.
                with store._WRITE_LOCK, closing(store._connect()) as conn:
                    conn.execute('BEGIN IMMEDIATE')
                    auth = conn.execute(
                        'SELECT email, status FROM user_auth WHERE seed=?', (seed,)
                    ).fetchone()
                    present = conn.execute('SELECT 1 FROM users WHERE seed=?', (seed,)).fetchone()
                    if auth and auth[1] == 'active' and not present:
                        tier, _, _ = _entitlement(conn, auth[0], seed, now)
                        from utils import globals
                        memory = globals.seed_map.get(seed)
                        account = memory.get('token', '') if isinstance(memory, dict) else ''
                        conn.execute(
                            'INSERT INTO users '
                            '(seed, plan_type, current_account, status, created_at, updated_at) '
                            'VALUES (?, ?, ?, ?, ?, ?)',
                            (seed, tier, account, 'frozen', now, now),
                        )
                    conn.execute('COMMIT')
            status = freeze_if_expired(seed, now)
            result['checked'] += 1
            result['frozen'] += status in ('frozen', 'holding')
        except (LifecycleDenied, StoreError):
            result['errors'] += 1
            logger.error('[lifecycle] Seed expiry reconciliation unavailable')
    return result
