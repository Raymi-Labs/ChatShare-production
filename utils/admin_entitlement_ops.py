"""Previewed, idempotent administrator mutations against one explicit entitlement.

Operations, audit events and user notifications share the financial SQLite DB.
Provider calls run only after a durable claim; ambiguous calls are never replayed.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass
from decimal import Decimal
import hashlib
import json
import time
import uuid

from utils import catalog_store, entitlement_store, payment, seat_store, seed_lifecycle, store


class OperationError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _text(value, name, limit=160):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise OperationError(f'请填写有效的{name}')
    return value.strip()


@dataclass(frozen=True)
class Command:
    action: str
    entitlement_id: str
    order_id: str
    expected_version: str
    reason: str
    operation_id: str
    extra_seconds: int = 0
    account_id: str = ''
    channel: str = ''
    reference: str = ''
    amount_minor: int = 0

    @classmethod
    def parse(cls, body):
        fields = {key: _text(body.get(key), label, limit) for key, label, limit in (
            ('action', '操作类型', 20), ('entitlement_id', '权益 ID', 160),
            ('order_id', '订单 ID', 160), ('expected_version', '权益版本', 100),
            ('reason', '操作原因', 500), ('operation_id', '操作 ID', 160))}
        action = fields['action']
        if action == 'compensate':
            seconds = body.get('extra_seconds')
            if type(seconds) is not int or not 0 < seconds <= 365 * 86400:
                raise OperationError('补时时长须为 1 秒至 365 天')
            fields['extra_seconds'] = seconds
        elif action == 'switch':
            fields['account_id'] = _text(body.get('account_id'), '目标账号 ID')
        elif action == 'refund':
            channel = body.get('channel')
            if channel not in ('offline', 'provider'):
                raise OperationError('请选择退款登记方式')
            amount = body.get('amount_minor')
            if type(amount) is not int or not 0 < amount <= 2**63 - 1:
                raise OperationError('退款金额须为正整数分')
            fields.update(channel=channel, amount_minor=amount)
            if channel == 'offline':
                fields['reference'] = _text(body.get('reference'), '已核实线下退款凭证', 240)
        else:
            raise OperationError('不支持的权益操作')
        return cls(**fields)


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def _prepare():
    # Resolve cold imports/schemas before entering the non-reentrant writer lock.
    seed_lifecycle._fleet_health()
    catalog_store.get('plus-shared-1m')
    store._ensure_notification_schema()
    with store._WRITE_LOCK, closing(store._connect()) as conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS admin_entitlement_operations (
            operation_id TEXT PRIMARY KEY, payload TEXT NOT NULL,
            result TEXT NOT NULL, order_id TEXT NOT NULL,
            action TEXT NOT NULL, status TEXT NOT NULL,
            created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS admin_entitlement_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL,
            status TEXT NOT NULL, occurred_at INTEGER NOT NULL, payload TEXT NOT NULL)''')
        conn.commit()


def _stored(conn, operation_id):
    row = conn.execute('SELECT payload,result FROM admin_entitlement_operations WHERE operation_id=?',
                       (operation_id,)).fetchone()
    return (json.loads(row[0]), json.loads(row[1])) if row else None


def get_operation(operation_id):
    _prepare()
    with closing(store._connect()) as conn:
        value = _stored(conn, operation_id)
        return value[1] if value else None


def _state(conn, eid, now):
    owner = conn.execute('''SELECT a.email,a.user_id,a.seed,a.status,e.tier
        FROM user_entitlements e JOIN user_auth a ON a.user_id=e.user_id
        WHERE e.entitlement_id=?''', (eid,)).fetchone()
    if owner is None:
        raise OperationError('未找到该权益', 404)
    email, user_id, seed, status, tier = owner
    item = next(row for row in entitlement_store._project(
        conn, email, (user_id, seed, status), now)['entitlements'] if row['entitlement_id'] == eid)
    linked = conn.execute('SELECT ' + ','.join('o.' + col.strip() for col in store._ORDER_COLS.split(',')) +
                          ' FROM orders o JOIN entitlement_orders l ON l.order_id=o.order_id '
                          'WHERE l.entitlement_id=? AND l.invalidated=0 AND l.source_email=o.email '
                          'AND l.source_plan=o.tier_id AND o.email=? ORDER BY o.order_id', (eid, email)).fetchall()
    orders = [store._order_row_to_dict(row) for row in linked]
    seat = seat_store.get(conn, eid)
    safe = {**item, 'seat': asdict(seat) if seat else None,
            'orders': [{key: row[key] for key in ('order_id', 'status', 'amount_minor', 'currency', 'expires_at')}
                       for row in orders]}
    # Source-derived version detects changes made through any writer, including
    # payment callbacks, recovery, seat generations and expiration boundaries.
    safe['version'] = hashlib.sha256(_json({'state': safe, 'orders': orders}).encode()).hexdigest()
    return safe, owner, orders


def lookup(query):
    query = _text(query, '邮箱、用户 ID、订单号或请求号', 512)
    _prepare()
    now = int(time.time())
    with closing(store._connect()) as conn:
        conn.execute('BEGIN')
        users = conn.execute('SELECT email,user_id FROM user_auth WHERE email=? OR user_id=?',
                             (query, query)).fetchall()
        users += conn.execute('SELECT a.email,a.user_id FROM orders o JOIN user_auth a ON a.email=o.email '
                              'WHERE o.order_id=?', (query,)).fetchall()
        # Bind request IDs to their exact owner; never expose upstream task IDs or bodies.
        requests = conn.execute('''SELECT a.email,a.user_id,d.entitlement_id,'paid'
            FROM usage_details d JOIN user_auth a ON a.user_id=d.user_id
            JOIN user_entitlements e ON e.entitlement_id=d.entitlement_id AND e.user_id=d.user_id
            WHERE d.request_id=?
            UNION ALL
            SELECT a.email,a.user_id,NULL,'trial'
            FROM experience_tasks t JOIN user_auth a ON a.email=t.email AND a.seed=t.seed
            WHERE t.attempt_id=?''', (query, query)).fetchall()
        users = set(users + [(row[0], row[1]) for row in requests])
        if len(users) > 1 or len(requests) > 1:
            raise OperationError('查询标识存在冲突，请使用唯一用户 ID 或其他订单号查询', 409)
        if not users:
            raise OperationError('没有找到对应用户、订单或请求号', 404)
        row = users.pop()
        matched_request = ({'request_id': query, 'entitlement_id': requests[0][2],
                            'source': requests[0][3]} if requests else None)
        items = [_state(conn, eid, now)[0] for (eid,) in conn.execute(
            'SELECT entitlement_id FROM user_entitlements WHERE user_id=? ORDER BY tier', (row[1],)).fetchall()]
        # Stable identifiers only. Tokens, upstream email and user seeds never leave the store.
        accounts = [{'account_id': aid, 'tier': tier, 'status': status}
                    for aid, tier, status in conn.execute(
                        'SELECT account_id,plan_type,status FROM accounts ORDER BY account_id').fetchall()]
        return {'user_id': row[1], 'email': row[0], 'entitlements': items, 'accounts': accounts,
                'matched_request': matched_request}


def _validate(conn, command, now):
    before, owner, orders = _state(conn, command.entitlement_id, now)
    if before['version'] != command.expected_version:
        raise OperationError('权益已发生变化，请重新查询并预览', 409)
    order = next((row for row in orders if row['order_id'] == command.order_id), None)
    if not order or order['status'] != 'paid':
        raise OperationError('订单须属于所选权益且已付款', 409)
    if command.action in ('compensate', 'switch') and command.order_id != before['source_order_id']:
        raise OperationError('请选取该权益当前生效的订单')
    if command.action == 'switch':
        if before['status'] not in ('active', 'pending_activation') or owner[3] != 'active':
            raise OperationError('只能为有效权益换号', 409)
        if before['seat'] and before['seat']['account_id'] == command.account_id:
            raise OperationError('目标账号与当前账号相同')
        target = conn.execute('SELECT token FROM accounts WHERE account_id=?', (command.account_id,)).fetchone()
        terms = catalog_store.order_terms(conn, command.order_id)
        if target is None or not terms or terms['seat_count'] <= 0:
            raise OperationError('目标账号或订单人数不可用', 409)
        if not store.account_accepts_new(conn, target[0]):
            raise OperationError('目标账号已停止新增分配', 409)
        if before['seat']:
            previous = conn.execute('SELECT token FROM accounts WHERE account_id=?',
                                    (before['seat']['account_id'],)).fetchone()
            if previous and target[0] in store.sibling_account_tokens(conn, previous[0]):
                raise OperationError('目标与当前账号属于同一个上游账号', 409)
        if seed_lifecycle._candidate_denial(conn, target[0], owner[4], owner[2], terms['seat_count'],
                                           terms['density'], now, vehicle_size=terms['seat_count']):
            raise OperationError('目标账号档次、健康状态或席位余量不符合要求', 409)
    receipt = None
    if command.action == 'refund':
        receipt = conn.execute('''SELECT provider,transaction_id,amount_minor,currency
            FROM payment_receipts WHERE order_id=? AND payment_status='verified' ''',
                               (command.order_id,)).fetchone()
        if receipt is None or command.amount_minor > receipt[2] or receipt[3] != order['currency']:
            raise OperationError('退款金额不能超过原已核实收款，且须存在对应收款记录')
        claimed = conn.execute("SELECT 1 FROM admin_entitlement_operations WHERE order_id=? "
                               "AND action='refund' AND status IN ('pending','unknown','confirmed')",
                               (command.order_id,)).fetchone()
        if claimed:
            raise OperationError('该订单已有退款记录，请核实原操作', 409)
    return before, owner, order, receipt


def _forecast(conn, command, before, owner, order, now):
    after = json.loads(_json(before))
    if command.action == 'compensate':
        after['expires_at'] += command.extra_seconds
        for row in after['orders']:
            if row['order_id'] == command.order_id:
                row['expires_at'] += command.extra_seconds
        seat = seat_store.get(conn, command.entitlement_id)
        account_id = None
        if seat is not None:
            account_id = seat_store.service_account(conn, seat, owner[0], owner[4], now)
            if not seat.released and not seat_store.retained(conn, seat, owner[0], owner[4], now):
                after['seat'].update(released=True, generation=seat.generation + 1)
        else:
            legacy = entitlement_store._legacy_binding(conn, owner[1:4], owner[4], now, [])
            identity = conn.execute('SELECT account_id,delivery_state FROM user_entitlements WHERE entitlement_id=?',
                                    (command.entitlement_id,)).fetchone()
            if identity == (legacy.account_id, 'adopted') and legacy.service_ready:
                account_id = legacy.account_id
        after['status'] = ('expired' if after['expires_at'] <= now else 'suspended' if owner[3] != 'active'
                           else 'active' if account_id else 'pending_activation')
        after['account_id'] = account_id if after['status'] == 'active' else None
        duration = (f'{command.extra_seconds // 3600} 小时' if command.extra_seconds % 3600 == 0
                    else f'{command.extra_seconds} 秒')
        impact = f'为 {before["tier"].capitalize()} 增加 {duration}使用时间；另一档权益不变。'
    elif command.action == 'switch':
        after['account_id'] = command.account_id
        after['status'] = 'active'
        after['seat'] = {'entitlement_id': command.entitlement_id, 'account_id': command.account_id,
                         'source_order_id': command.order_id, 'density': order['snapshot_density'],
                         'generation': (before['seat']['generation'] + 1) if before['seat'] else 1, 'released': False}
        impact = '切换所选权益的服务账号，保留到期时间；优先恢复聊天，不保证旧账号记录可读。'
    else:
        for row in after['orders']:
            if row['order_id'] == command.order_id:
                row['status'] = 'refunded' if command.channel == 'offline' else 'refunding'
        remaining = [row for row in after['orders'] if row['status'] == 'paid' and row['expires_at']]
        latest = max(remaining, key=lambda row: (row['expires_at'], row['order_id']), default=None)
        seat = seat_store.get(conn, command.entitlement_id)
        account_id = None
        if seat and seat.source_order_id != command.order_id:
            account_id = seat_store.service_account(conn, seat, owner[0], owner[4], now)
        elif seat and not seat.released:
            after['seat'].update(released=True, generation=seat.generation + 1)
        if seat is None:
            legacy = entitlement_store._legacy_binding(conn, owner[1:4], owner[4], now, [])
            identity = conn.execute('SELECT account_id,delivery_state FROM user_entitlements WHERE entitlement_id=?',
                                    (command.entitlement_id,)).fetchone()
            if identity == (legacy.account_id, 'adopted') and legacy.service_ready:
                account_id = legacy.account_id
        status = ('revoked' if latest is None else 'expired' if latest['expires_at'] <= now
                  else 'suspended' if owner[3] != 'active' else 'active' if account_id else 'pending_activation')
        after.update(expires_at=latest['expires_at'] if latest else None,
                     source_order_id=latest['order_id'] if latest else None,
                     status=status, account_id=account_id if status == 'active' else None)
        impact = ('登记已核实线下退款' if command.channel == 'offline' else '向原付款渠道发起退款')
        impact += '，停止该订单的使用权限；其他已付款订单不变。部分金额退款也会收回该订单全部剩余时长。'
    return {'before': before, 'after': after, 'impact': impact}


def preview(body):
    command = Command.parse(body)
    _prepare()
    with closing(store._connect()) as conn:
        conn.execute('BEGIN')
        before, owner, order, _ = _validate(conn, command, int(time.time()))
        return _forecast(conn, command, before, owner, order, int(time.time()))


def _append_event(conn, event):
    """Audit seam: failure here must roll back every local effect of this step."""
    conn.execute('INSERT INTO admin_entitlement_events (event_id,status,occurred_at,payload) VALUES (?,?,?,?)',
                 (event['event_id'], event['status'], event['occurred_at'], _json(event)))


def _record(conn, command, result, email, now):
    conn.execute('''INSERT INTO admin_entitlement_operations
        (operation_id,payload,result,order_id,action,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)
        ON CONFLICT(operation_id) DO UPDATE SET result=excluded.result,status=excluded.status,updated_at=excluded.updated_at''',
        (command.operation_id, _json(asdict(command)), _json(result), command.order_id,
         command.action, result['status'], now, now))
    _append_event(conn, result)
    kind = 'entitlement_adjusted'
    if command.action == 'refund':
        kind = {'confirmed': 'refund_offline_recorded' if command.channel == 'offline' else 'refund_resolved',
                'failed': 'refund_failed'}.get(result['status'], 'refund_verification_pending')
    category = 'transaction' if command.action == 'refund' else 'entitlement'
    facts = _json({'action': command.action, 'status': result['status'], 'tier': result['before']['tier']})
    conn.execute('''INSERT INTO notifications
        (email,category,kind,subject_type,subject_id,occurred_at,dedupe_key,facts,created_at)
        VALUES (?,?,?,'entitlement',?,?,?,?,?)
        ON CONFLICT(email,dedupe_key) WHERE dedupe_key<>'' DO UPDATE SET
        kind=excluded.kind,occurred_at=excluded.occurred_at,facts=excluded.facts''',
        (email, category, kind, command.entitlement_id, now, result['event_id'], facts, now))


def commit(body, actor):
    if body.get('confirmed') is not True:
        raise OperationError('请先预览并确认操作影响')
    command = Command.parse(body)
    actor = _text(actor, '管理员身份')
    _prepare()
    now = int(time.time())
    with store._WRITE_LOCK, closing(store._connect()) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            existing = _stored(conn, command.operation_id)
            if existing:
                if existing[0] != asdict(command):
                    raise OperationError('操作 ID 已用于其他参数，请重新预览', 409)
                return existing[1]
            before, owner, order, receipt = _validate(conn, command, now)
            forecast = _forecast(conn, command, before, owner, order, now)
            if command.action == 'compensate':
                # An already-ended reservation cannot be resurrected after its
                # capacity may have been assigned to someone else.
                seat_store.reconcile(conn, command.entitlement_id, owner[0], owner[4], now)
                conn.execute('UPDATE orders SET expires_at=expires_at+?,updated_at=? WHERE order_id=?',
                             (command.extra_seconds, now, command.order_id))
                status = 'completed'
            elif command.action == 'switch':
                terms = catalog_store.order_terms(conn, command.order_id)
                token = conn.execute('SELECT token FROM accounts WHERE account_id=?', (command.account_id,)).fetchone()[0]
                catalog_store.bind_vehicle(conn, token, terms['seat_count'])
                seat_store.bind(conn, command.entitlement_id, command.account_id, command.order_id, terms['density'])
                status = 'completed'
            else:
                status = 'confirmed' if command.channel == 'offline' else 'pending'
                conn.execute('UPDATE orders SET status=?,updated_at=? WHERE order_id=?',
                             ('refunded' if status == 'confirmed' else 'refunding', now, command.order_id))
            # Projection and seat reconciliation share this transaction.
            entitlement_store.sync_on_conn(conn, owner[0], now)
            result = {**forecast, 'after': _state(conn, command.entitlement_id, now)[0],
                      'operation_id': command.operation_id, 'action': command.action, 'status': status,
                      'actor': actor, 'reason': command.reason, 'event_id': 'ent-op:' + uuid.uuid4().hex,
                      'occurred_at': now}
            if command.action == 'refund':
                result.update(channel=command.channel, reference=command.reference, amount_minor=command.amount_minor,
                              confirmation_source='verified_offline' if command.channel == 'offline' else 'awaiting_provider')
            _record(conn, command, result, owner[0], now)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    if command.action != 'refund' or command.channel != 'provider':
        return result
    # A process crash or lost response after this point can only be reconciled;
    # neither duplicate commit nor another operation may send a second refund.
    try:
        provider = payment.get_provider(receipt[0])
        outcome = payment.accept_refund(provider, provider.refund(order, receipt[1], Decimal(command.amount_minor) / 100))
    except Exception:
        outcome = None
    return _resolve(command.operation_id, outcome)


def _resolve(operation_id, outcome):
    now = int(time.time())
    with store._WRITE_LOCK, closing(store._connect()) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            payload, result = _stored(conn, operation_id)
            command = Command(**payload)
            if result['status'] in ('confirmed', 'failed'):
                return result
            status = ('confirmed' if outcome.status == payment.REFUND_SUCCEEDED else
                      'failed' if outcome.status == payment.REFUND_FAILED else 'pending') if outcome else 'unknown'
            if status == result['status']:
                return result
            if status in ('confirmed', 'failed'):
                conn.execute("UPDATE orders SET status=?,updated_at=? WHERE order_id=? AND status='refunding'",
                             ('refunded' if status == 'confirmed' else 'paid', now, command.order_id))
            email = conn.execute('SELECT email FROM orders WHERE order_id=?', (command.order_id,)).fetchone()[0]
            entitlement_store.sync_on_conn(conn, email, now)
            result = {**result, 'status': status, 'occurred_at': now,
                      'after': _state(conn, command.entitlement_id, now)[0],
                      'confirmation_source': {'confirmed': 'provider', 'failed': 'provider_rejected'}.get(status, 'awaiting_provider')}
            # Keep provider text out of the page and audit payload.
            _record(conn, command, result, email, now)
            conn.commit()
            return result
        except BaseException:
            conn.rollback()
            raise


def reconcile(operation_id):
    operation_id = _text(operation_id, '操作 ID')
    _prepare()
    with closing(store._connect()) as conn:
        existing = _stored(conn, operation_id)
        if not existing:
            raise OperationError('没有找到该操作', 404)
        payload, result = existing
        if payload['action'] != 'refund' or payload['channel'] != 'provider' or result['status'] in ('confirmed', 'failed'):
            return result
        receipt = conn.execute('SELECT provider,transaction_id FROM payment_receipts WHERE order_id=?',
                               (payload['order_id'],)).fetchone()
        row = conn.execute('SELECT ' + store._ORDER_COLS + ' FROM orders WHERE order_id=?',
                           (payload['order_id'],)).fetchone()
    # Deliberately do not use provider.query: a paid order is not refund evidence.
    try:
        provider = payment.get_provider(receipt[0])
        query = getattr(provider, 'query_refund', None)
        outcome = payment.accept_refund(provider, query(store._order_row_to_dict(row), receipt[1])) if callable(query) else None
    except Exception:
        outcome = None
    return _resolve(operation_id, outcome)
