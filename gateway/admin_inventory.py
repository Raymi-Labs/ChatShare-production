"""Desktop operator workspace. Existing credential tools remain behind its drawer."""
import asyncio
import hashlib
import sqlite3
from urllib.parse import urlencode

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from app import templates
from gateway import admin
from utils import admin_entitlement_ops as ops, pool_inventory, pool_switch, pool_filters, store, user_csrf


def root():
    return ('/' + admin.api_prefix if admin.api_prefix else '') + '/admin/pool'


def view(params):
    data = pool_inventory.snapshot()
    all_rows = data['rows']
    from utils import feature_quota_service
    quota_states = feature_quota_service.inventory_states()
    for row in all_rows:
        row['research_quota'] = quota_states.get(row['operation_id'], 'unknown')
    query = pool_filters.normalize(params)
    q = query['q']
    data['pool_total'] = sum(not r['archived'] for r in all_rows)
    data['todos'] = [r for r in all_rows if r['health'] != 'healthy' and not r['archived']]
    rows = pool_filters.apply(all_rows, query)
    data['facets'] = pool_filters.facets(all_rows, query, data['health_history'])
    data['user'] = None
    if q:
        with store._connect() as conn:
            user = conn.execute('SELECT email FROM user_auth WHERE lower(email)=?', (q.lower(),)).fetchone()
        if user:
            found = ops.lookup(user[0])
            relations = []
            for ent in found['entitlements']:
                seat = ent.get('seat')
                match = next((r for r in all_rows if any(s.get('entitlement_id') == ent['entitlement_id'] for s in r['seats'])), None)
                relations.append({'tier': ent['tier'], 'status': ent['status'], 'account': match,
                                  'expires_at': ent['expires_at'], 'released': bool(seat and seat['released'])})
            data['user'] = {'email': found['email'], 'relations': relations}
    data['total'] = len(rows)
    data['mount_scale'] = max((r['mounts'] for r in rows), default=1) or 1
    data['filter_labels'] = {'plan': '档位', 'purpose': '用途', 'vehicle': '车型',
                             'health': '健康检测', 'admission': '新增分配', 'occupancy': '占用', 'research_quota': '研究额度'}
    data['groups'] = sorted({r['group'] for r in all_rows if r['group']})
    data['tags'] = sorted({tag for r in all_rows for tag in r['tags']})
    data['health_distribution'] = []
    for key in dict.fromkeys(r['health_reasons'][0]['key'] if r['health_reasons'] else r['health'] for r in rows):
        matched = [r for r in rows if (r['health_reasons'][0]['key'] if r['health_reasons'] else r['health']) == key]
        label = matched[0]['health_reasons'][0]['label'] if matched[0]['health_reasons'] else matched[0]['health_label']
        data['health_distribution'].append({'key': key, 'label': label, 'count': len(matched)})
    for supply in data['supply']:
        fleet = [r for r in all_rows if not r['archived'] and r['tier'] == supply['tier'] and r['pool_purpose'] == 'paid']
        supply['composition'] = [{'state': state, 'label': label,
                                  'count': sum(s['state'] == state for r in fleet for s in r['seats'])}
                                 for state, label in pool_inventory.STATE_LABELS.items()]
        supply['seat_total'] = sum(s['count'] for s in supply['composition'])

    try:
        size, page = int(params.get('size', 20)), int(params.get('page', 1))
    except (ValueError, TypeError):
        size, page = 20, 1
    size = size if size in (20, 50, 100) else 20
    pages = max(1, (len(rows) + size - 1) // size)
    page = max(1, min(page, pages))
    data.update(rows=rows[(page - 1) * size:page * size], page=page, pages=pages, size=size)
    selected = params.get('account', '')
    data['detail'] = next((r for r in all_rows if r['id'] == selected), None)
    data['missing_account'] = bool(selected and data['detail'] is None)
    data['all_ids'] = [r['operation_id'] for r in rows]
    query.update(size=size, page=page)
    data['query'] = query
    data['tier_links'] = {tier: root() + '?' + urlencode({**query, 'plan': tier, 'page': 1}) for tier in ('plus', 'pro')}
    data['previous'] = root() + '?' + urlencode({**query, 'page': page - 1})
    data['next'] = root() + '?' + urlencode({**query, 'page': page + 1})
    data['back'] = root() + '?' + urlencode(query)
    for dimension, options in data['facets'].items():
        for option in options:
            option['href'] = root() + '?' + urlencode({**query, dimension: option['value'], 'page': 1})
    data['detail_tab'] = params.get('tab') if params.get('tab') in ('overview', 'users', 'credentials', 'health', 'quotas', 'events') else 'overview'

    for row in all_rows:
        row['href'] = root() + '?' + urlencode({**query, 'account': row['id']})
    if data['detail']:
        with store._connect() as conn:
            group = pool_inventory.resolve(conn, selected)
            data['detail']['events'] = history(conn, group)
            from utils import feature_quota_service
            data['detail']['quotas'] = feature_quota_service.account_view(group[0]['account_id'])
            data['detail']['quota_allocation'] = feature_quota_service.allocation_view(group[0]['account_id'])
            from gateway.admin_pool import _credential_presence
            from utils.credential_maintenance import bundle_for, expiry
            import json
            data['detail']['related_egress'] = [r for r in all_rows if r['egress'] and r['egress'] == data['detail']['egress'] and r['id'] != selected]
            data['detail']['credentials'] = []
            for credential in group:
                meta = json.loads(credential.get('refresh_info') or '{}')
                presence = _credential_presence(credential)
                data['detail']['credentials'].append({'id': credential['account_id'],
                    'version': credential['credential_version'],
                    'presence': {label: presence[key] for label, key in (
                        ('AT', 'access_token'), ('ST', 'session_token'), ('RT', 'refresh_token'))},
                    'access_expires_at': expiry(bundle_for(credential, meta)),
                    'refreshed_at': (meta.get('maintenance') or {}).get('checked_at')})

    return data


def history(conn, group):
    import json
    events = []
    for row in group:
        info = json.loads(row.get('refresh_info') or '{}')
        maintenance = info.get('maintenance') or {}
        if maintenance.get('checked_at'):
            events.append({'at': maintenance['checked_at'], 'label': '自动维护',
                           'state': {'credential_ready': '成功', 'refresh_in_progress': '执行中',
                                     'refresh_uncertain': '需要核实', 'refresh_failed': '稍后重试',
                                     'reauth_required': '需要更新凭据'}.get(maintenance.get('state'), '已记录')})
    controls = pool_inventory._controls(conn)
    for row in group:
        c = controls.get(row['account_id'], {})
        if c.get('updated_at'):
            labels = {'pause': '停止新增', 'resume': '恢复新增', 'archive': '归档', 'unarchive': '恢复归档', 'note': '更新备注'}
            for event in c.get('events', [{'action': c.get('last_action'), 'at': c['updated_at']}]):
                events.append({'at': event['at'], 'label': labels.get(event['action'], '管理操作'), 'state': '完成'})
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='admin_entitlement_events'").fetchone():
        ids = {r['account_id'] for r in group}
        for raw, at in conn.execute('SELECT payload,occurred_at FROM admin_entitlement_events ORDER BY id DESC LIMIT 300'):
            event = json.loads(raw)
            accounts = {((event.get(k) or {}).get('seat') or {}).get('account_id') for k in ('before', 'after')}
            if ids.intersection(accounts):
                events.append({'at': at, 'label': {'switch': '用户换号', 'compensate': '权益补时', 'refund': '退款处置'}.get(event.get('action'), '权益操作'), 'state': '已记录'})
    from utils import pool_health_evidence
    for row in group:
        for old, new, at in conn.execute('SELECT old_purpose,purpose,created_at FROM promotion_pool_audit WHERE account_id=?', (row['account_id'],)):
            events.append({'at': at, 'label': '用途调整', 'state': ('福利' if old == 'benefits' else '正式') + ' → ' + ('福利' if new == 'benefits' else '正式')})
        saved = conn.execute('SELECT value FROM meta WHERE key=?', (pool_health_evidence.HISTORY_PREFIX + row['account_id'],)).fetchone()
        for item in (json.loads(saved[0]) if saved else {}).values():
            events.append({'at': item['last_seen'], 'label': item['label'], 'state': '历史记录 · 凭据第' + str(item.get('credential_version') or '未知') + '代'})
    unique = {(e['at'], e['label'], e['state']): e for e in events}
    return sorted(unique.values(), key=lambda e: e['at'], reverse=True)[:20]


async def page(request: Request):
    from gateway.admin_pool import _require_pool_page
    redirect = _require_pool_page(request)
    if redirect is not None:
        return redirect
    try:
        pool_filters.normalize(request.query_params)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    try:
        payload = await asyncio.to_thread(view, request.query_params)
    except (sqlite3.Error, store.StoreError, ValueError):
        payload = {'available': False, 'pool_total': 0, 'rows': [], 'all_ids': [], 'query': {}}
    return templates.TemplateResponse('admin_inventory.html', {'request': request, 'api_prefix': admin.api_prefix,
        'nav_active': 'pool', 'pool_root': root(), 'payload': payload}, headers={'Cache-Control': 'no-store'})


async def data(request: Request):
    admin.require_admin_auth(request)
    try:
        pool_filters.normalize(request.query_params)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    try:
        payload = await asyncio.to_thread(view, request.query_params)
    except (sqlite3.Error, store.StoreError, ValueError):
        raise HTTPException(503, '号池数据暂不可用，请重试') from None
    return JSONResponse(payload, headers={'Cache-Control': 'no-store'})


async def mutate(request: Request):
    admin.require_admin_auth(request)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, '请提交有效操作') from None
    if not isinstance(body, dict):
        raise HTTPException(400, '请提交有效操作')
    user_csrf.verify(request, body.get('csrf_token'))
    actor = 'admin:' + hashlib.sha256(admin.get_current_admin_token(request).encode()).hexdigest()[:16]
    action = body.get('action')
    try:
        if action == 'quota-sync':
            from utils import feature_quota_service
            with store._connect() as conn:
                group = pool_inventory.resolve(conn, body.get('account_id'))
            if not group:
                raise ValueError('账号不存在')
            representative = min(group, key=store._representative_rank)
            try:
                await feature_quota_service.sync(representative['account_id'])
                feature_quota_service.allocate_formal(representative['account_id'])
            except (ValueError, TimeoutError):
                raise HTTPException(503, '额度暂时无法同步，请稍后重试；账号健康状态不受影响') from None
            result = {'ok': True}
        elif action == 'purpose-preview':
            result = await asyncio.to_thread(purpose_preview, body.get('account_id'), body.get('purpose'))
        elif action == 'purpose-commit':
            if body.get('confirmed') is not True or body.get('expected_purpose') not in ('paid', 'benefits'):
                raise ValueError('请先确认用途调整预览')
            from utils import promotion_pool
            result = await asyncio.to_thread(promotion_pool.set_purpose, body.get('account_id'),
                body.get('purpose'), expected_purpose=body.get('expected_purpose'))
        elif action == 'switch-preview':
            result = await asyncio.to_thread(pool_switch.preview, body.get('account_id'), body.get('selected'))
        elif action == 'switch-commit':
            if body.get('confirmed') is not True:
                raise ValueError('请先确认换号预览')
            result = await asyncio.to_thread(pool_switch.commit, body.get('batch_id', ''), actor)
        else:
            await asyncio.to_thread(pool_inventory.control, body.get('account_id'), action, body.get('note'), actor)
            result = {'ok': True}
    except ops.OperationError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except (sqlite3.Error, store.StoreError):
        raise HTTPException(503, '操作记录暂不可用，请重试核实') from None
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})


async def switch_result(request: Request, batch_id: str = ''):
    admin.require_admin_auth(request)
    try:
        return JSONResponse(await asyncio.to_thread(pool_switch.get, batch_id), headers={'Cache-Control': 'no-store'})
    except ops.OperationError as exc:
        raise HTTPException(exc.status, str(exc)) from None


def purpose_preview(account_id, target):
    from utils import promotion_pool
    from contextlib import closing
    import time
    now = int(time.time())
    pool_inventory.seed_lifecycle._fleet_health()
    with closing(store._connect()) as conn:
        conn.execute('BEGIN')
        rows, current = promotion_pool._validate_change(conn, account_id, target, now)
        from utils.antiban import state
        with store.account_identity_snapshot(conn), state.read_snapshot(conn):
            snapshot = pool_inventory.on_conn(conn, now)
        account = next(r for r in snapshot['rows'] if any(a['account_id'] == r['id'] for a in rows))
        supply = next(s for s in snapshot['supply'] if s['tier'] == account['tier'])
        changed = current != target and not account['archived']
        return {'account_id': account_id, 'purpose': target, 'expected_purpose': current,
                'tier': account['tier'], 'credentials': len(rows),
                'before': {'paid': supply['paid'], 'benefits': supply['benefits']},
                'after': {'paid': supply['paid'] + (1 if target == 'paid' else -1) * changed,
                          'benefits': supply['benefits'] + (1 if target == 'benefits' else -1) * changed},
                'removed_sellable': sum(o['vacant'] for o in account['offers'] if o['size'] == account['size']) if target == 'benefits' else 0}
