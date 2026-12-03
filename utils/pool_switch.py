"""Durable batch previews; each switch reuses audited entitlement operations."""
from contextlib import closing
import json
import time
import uuid

from utils import admin_entitlement_ops as ops
from utils import pool_inventory, seat_store, seed_lifecycle, store

PREFIX = 'pool.switch.v1:'


def preview(account_id, selected=None):
    ops._prepare()
    now, batch_id = int(time.time()), uuid.uuid4().hex
    results = []
    with store._WRITE_LOCK, closing(store._connect()) as conn:
        conn.execute('BEGIN IMMEDIATE')
        group = pool_inventory.resolve(conn, account_id)
        if not group:
            raise ops.OperationError('账号不存在', 404)
        ids = [r['account_id'] for r in group]
        eids = [r[0] for r in conn.execute('SELECT entitlement_id FROM entitlement_seats WHERE released=0 '
                'AND account_id IN (' + ','.join('?' for _ in ids) + ') ORDER BY entitlement_id', ids)]
        if selected is not None:
            if (not isinstance(selected, list) or any(not isinstance(eid, str) for eid in selected)
                    or not set(selected).issubset(eids)):
                raise ops.OperationError('所选权益不属于当前账号')
            eids = [eid for eid in eids if eid in selected]
        conn.execute('SAVEPOINT forecast')
        for eid in eids:
            before, owner, orders = ops._state(conn, eid, now)
            if before['status'] not in ('active', 'pending_activation'):
                continue
            terms = ops.catalog_store.order_terms(conn, before['source_order_id'])
            candidates = seed_lifecycle.allocation_candidates(
                conn, owner[4], terms['density'], terms['seat_count'], owner[2], now,
                excluded=[r['token'] for r in group])
            row = {'email': owner[0], 'entitlement_id': eid, 'tier': owner[4],
                   'expires_at': before['expires_at'], 'status': 'unavailable', 'reason': '暂无兼容余位'}
            from utils import feature_quota_service, feature_quotas
            resource,_ = feature_quota_service.resource_group(conn,group[0]['account_id'])
            quota_slot = conn.execute('SELECT slot FROM feature_quota_slots WHERE account_id=? AND owner=?',(resource,eid)).fetchone()
            quota = feature_quotas.balance(conn,resource,'deep_research',quota_slot[0],now=now) if quota_slot else {}
            row['research_remaining_cap'] = quota.get('available')
            row['research_reset_at'] = quota.get('reset_at')
            if candidates:
                token, target = candidates[0]
                command = {'action': 'switch', 'entitlement_id': eid, 'order_id': before['source_order_id'],
                           'expected_version': before['version'], 'reason': '号池故障换号',
                           'operation_id': 'pool-' + batch_id + '-' + eid, 'account_id': target, 'confirmed': True}
                row.update(status='ready', reason='', command=command,
                           target_id=pool_inventory.group_id(pool_inventory.resolve(conn, target)),
                           target_email=conn.execute('SELECT real_email FROM accounts WHERE account_id=?', (target,)).fetchone()[0])
                ops.catalog_store.bind_vehicle(conn, token, terms['seat_count'])
                seat_store.bind(conn, eid, target, before['source_order_id'], terms['density'])
            results.append(row)
        conn.execute('ROLLBACK TO forecast')
        conn.execute('RELEASE forecast')
        body = {'batch_id': batch_id, 'account_id': account_id, 'created_at': now, 'items': results}
        conn.execute('INSERT INTO meta(key,value) VALUES (?,?)', (PREFIX + batch_id, json.dumps(body)))
        conn.commit()
    return public(body)


def public(body):
    return {**body, 'items': [{k: v for k, v in r.items() if k != 'command'} for r in body['items']]}


def _read(batch_id):
    raw = store.get_meta(PREFIX + batch_id, strict=True)
    if not raw:
        raise ops.OperationError('换号预览不存在', 404)
    return json.loads(raw)


def get(batch_id):
    body = _read(batch_id)
    for row in body['items']:
        if row.get('command'):
            saved = ops.get_operation(row['command']['operation_id'])
            if saved:
                row.update(status=saved['status'], reason='')
    return public(body)


def commit(batch_id, actor):
    body = _read(batch_id)
    for row in body['items']:
        command = row.get('command')
        if not command:
            continue
        saved = ops.get_operation(command['operation_id'])
        if saved:
            row.update(status=saved['status'], reason='')
            continue
        if int(time.time()) - body['created_at'] > 900:
            row.update(status='failed', reason='预览已过期，请重新预览剩余用户')
            continue
        try:
            result = ops.commit(command, actor)
            row.update(status=result['status'], reason='')
        except ops.OperationError as exc:
            row.update(status='failed', reason=str(exc))
    with store._WRITE_LOCK, closing(store._connect()) as conn:
        conn.execute('UPDATE meta SET value=? WHERE key=?', (json.dumps(body), PREFIX + batch_id))
        conn.commit()
    return public(body)
