"""Unified management API. The browser never selects an upstream URL or DB.

Four logical workspaces, three owning services. Owner APIs enforce domain
invariants; operations are replayable by their original id, never by minting
a fresh id after a timeout.
"""
import asyncio
import hashlib
import json
import re
from urllib.parse import urlencode, urlsplit
from pathlib import Path
import httpx
from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, RedirectResponse
from .service import BusinessError
from . import operator
from . import ops_reports
from . import skill_policy

SOURCES = {
    'public-business': ('公益站 · 业务', 'public', ('feedback', 'leases', 'queue', 'tasks', 'logs', 'audit', 'legacy-audit')),
    'public-pool': ('公益站 · 号池', 'public', ('accounts', 'health', 'slots', 'proxies', 'imports', 'operations', 'audit', 'legacy-audit')),
    'commercial-business': ('商业站 · 业务', 'business', ('customers', 'orders', 'entitlements', 'products', 'payments', 'adjustments', 'migration', 'audit', 'business-audit')),
    'commercial-pool': ('共享号池', 'commercial', ('accounts', 'live-pool', 'inventory', 'health', 'slots', 'proxies', 'leases', 'access', 'tasks', 'imports', 'operations', 'logs', 'audit', 'legacy-audit', 'archived-accounts', 'archived-proxies')),
}
BUSINESS = {
    'customers': ('users', 'id', 'id,email,is_admin,verified_at,created_at,banned_at', '客户', ['kick', 'ban']),
    'orders': ('orders', 'id', 'id,user_id,product_id,tier,pool_policy,price_cents,status,created_at,paid_at,expires_at,error_code', '订单', ['reconcile', 'refund-record']),
    'entitlements': ('entitlements', 'id', 'id,user_id,grant_id,tier,pool_policy,expires_at,retain_until,account_alias,status,updated_at', '权益', ['compensate']),
    'products': ('products', 'product_id', 'product_id,enabled', '商品', ['toggle']),
    'migration': ('migration_rows', 'source_id', 'source_id,user_ref,order_ref,account_ref,promise,state,created_at', '迁移核对', ['review']),
    'audit': ('admin_operations', 'operation_id', 'operation_id,actor,source,resource,target,action,reason,state,created_at,updated_at', '管理审计', []),
    'payments': ('payment_events', 'provider_txn', 'provider_txn,order_id,price_cents,received_at', '支付流水', []),
    'adjustments': ('manual_adjustments', 'id', 'id,order_id,kind,amount,reason,at', '退款记账', []),
    'business-audit': ('audit', 'id', 'id,actor,action,object_id,at', '历史审计', []),
}
LABELS = {**{k: v[3] for k, v in BUSINESS.items()}, 'accounts': '账号', 'slots': '槽位', 'proxies': '代理', 'tasks': '任务', 'imports': '导入记录', 'operations': '槽位操作', 'feedback': '用户反馈', 'legacy-audit': '历史审计'}
LABELS.update(health='账号健康', leases='席位记录', queue='候补队列', inventory='商业库存')
LABELS['logs'] = '诊断日志'
LABELS['access'] = '独立授权'
LABELS.update({'archived-accounts': '归档账号', 'archived-proxies': '归档代理', 'live-pool': '在役号池'})
SCHEMA = '''CREATE TABLE IF NOT EXISTS admin_operations (
 operation_id TEXT PRIMARY KEY, actor TEXT NOT NULL, source TEXT NOT NULL,
 resource TEXT NOT NULL, target TEXT NOT NULL, action TEXT NOT NULL,
 reason TEXT NOT NULL, fingerprint TEXT NOT NULL, state TEXT NOT NULL,
 result TEXT NOT NULL DEFAULT '{}', created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
);'''


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def business_row(c, resource, target):
    if resource not in BUSINESS:
        raise BusinessError('not_found', 404)
    table, pk, columns, _, _ = BUSINESS[resource]
    row = c.execute(f'SELECT {columns} FROM {table} WHERE {pk}=?', (target,)).fetchone()
    if row is None:
        raise BusinessError('not_found', 404)
    return dict(row)


def business_list(db, service, resource, q, page):
    table, pk, columns, label, actions = BUSINESS[resource]
    names = columns.split(',')
    where = ' WHERE ' + ' OR '.join(f'CAST({col} AS TEXT) LIKE ? ESCAPE \'\\\'' for col in names) if q else ''
    pattern = '%' + q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
    args = [pattern] * len(names) if q else []
    total = db.one(f'SELECT COUNT(*) n FROM {table}' + where, args)['n']
    ordering = ('created_at DESC,' if 'created_at' in names else 'at DESC,' if 'at' in names else '') + pk + ' DESC'
    rows = db.query(f'SELECT {columns} FROM {table}' + where + f' ORDER BY {ordering} LIMIT 50 OFFSET ?', (*args, (page - 1) * 50))
    products = {p['product_id']: p for p in service.catalog()} if resource == 'products' else {}
    for row in rows:
        row['_version'] = digest(row)
        row['_id'] = str(row[pk])
        if resource == 'products':
            row.update({k: v for k, v in products.get(row['product_id'], {}).items() if k in ('title', 'price_cents', 'duration_seconds', 'pool_policy', 'tier')})
    if products:
        names += ['title', 'price_cents', 'duration_seconds', 'pool_policy', 'tier']
    return dict(resource=resource, label=label, columns=names, rows=rows, total=total, page=page, page_size=50, actions=actions)


def validate(data):
    if not isinstance(data, dict) or set(data) - {'operation_id', 'resource', 'target', 'action', 'reason', 'version', 'values'}:
        raise BusinessError('invalid_operation', 422)
    for key in ('operation_id', 'resource', 'target', 'action', 'reason'):
        if not isinstance(data.get(key), str):
            raise BusinessError('invalid_operation', 422)
    if not re.fullmatch(r'[A-Za-z0-9_-]{16,100}', data['operation_id']) or not 1 <= len(data['reason'].strip()) <= 300 or len(data['target']) > 128 or not isinstance(data.get('values'), dict):
        raise BusinessError('invalid_operation', 422)


def journal(c, actor, source, data, at):
    old = c.execute('SELECT * FROM admin_operations WHERE operation_id=?', (data['operation_id'],)).fetchone()
    fingerprint = digest(data)
    if old:
        if old['actor'] != actor or old['source'] != source or old['fingerprint'] != fingerprint:
            raise BusinessError('operation_conflict', 409)
        return dict(old)
    c.execute('INSERT INTO admin_operations(operation_id,actor,source,resource,target,action,reason,fingerprint,state,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
              (data['operation_id'], actor, source, data['resource'], data['target'], data['action'], data['reason'], fingerprint, 'pending', at, at))
    return None


def finish(c, op, result, at):
    c.execute('UPDATE admin_operations SET state=?,result=?,updated_at=? WHERE operation_id=?', (result['state'], json.dumps(result), at, op))


def local_mutation(service, actor, source, data, at, *, skill=False):
    db = service.db
    with db.transaction() as c:
        old = journal(c, actor, source, data, at)
        if old and old['state'] in ('applied', 'queued', 'rejected'):
            return json.loads(old['result'])
        r, action, target, values = (data[k] for k in ('resource', 'action', 'target', 'values'))
        current = business_row(c, r, target)
        if data.get('version') != digest(current):
            raise BusinessError('record_changed', 409)
        result = {'operation_id': data['operation_id'], 'state': 'applied'}
        if r == 'products' and action == 'toggle' and type(values.get('enabled')) is bool:
            c.execute('UPDATE products SET enabled=? WHERE product_id=?', (int(values['enabled']), target))
        elif r == 'customers' and action == 'kick':
            if target == actor.removeprefix('admin:'):
                raise BusinessError('cannot_kick_self', 409)
            c.execute('DELETE FROM sessions WHERE user_id=?', (target,))
        elif r == 'migration' and action == 'review' and values.get('state') in ('pending', 'verified', 'exception'):
            c.execute('UPDATE migration_rows SET state=? WHERE source_id=?', (values['state'], target))
        elif r == 'orders' and action == 'reconcile':
            if current['status'] != 'paid_pending' or current['paid_at'] is None:
                raise BusinessError('not_pending', 409)
            if skill:
                proof = c.execute('SELECT price_cents FROM payment_events WHERE order_id=?', (target,)).fetchone()
                customer = c.execute('SELECT banned_at FROM users WHERE id=?', (current['user_id'],)).fetchone()
                if not proof or proof['price_cents'] != current['price_cents'] or not customer or customer['banned_at'] is not None:
                    raise BusinessError('verified_payment_required', 409)
            c.execute('UPDATE orders SET next_attempt_at=0 WHERE id=?', (target,))
            result['state'] = 'queued'
        elif r == 'orders' and action == 'refund-record':
            cents = values.get('cents')
            if type(cents) is not int or cents <= 0 or current['paid_at'] is None:
                raise BusinessError('invalid_refund', 422)
            total = c.execute("SELECT COALESCE(SUM(amount),0) FROM manual_adjustments WHERE order_id=? AND kind='refund_record'", (target,)).fetchone()[0]
            if total + cents > current['price_cents']:
                raise BusinessError('refund_exceeds_payment', 409)
            c.execute('INSERT INTO manual_adjustments VALUES (?,?,?,?,?,?)', (data['operation_id'], target, 'refund_record', cents, data['reason'], at))
        else:
            raise BusinessError('unsupported_action', 422)
        db.audit(c, actor, 'management.' + action, target, 'operation=' + data['operation_id'], at)
        finish(c, data['operation_id'], result, at)
    return result


def install(app, service, settings, user, body, clock):
    db = service.db
    with db.transaction() as c:
        c.execute(SCHEMA)
    ops_reports.install(app, settings, user)

    def route(source, resource=None):
        spec = SOURCES.get(source)
        if not spec or resource is not None and resource not in spec[2]:
            raise BusinessError('not_found', 404)
        return spec

    async def remote(owner, actor, method, path, binary=False, *, probe=False, skill=False, **kwargs):
        url = getattr(settings, 'management_' + owner + '_url')
        key = getattr(settings, 'management_' + owner + '_key')
        if owner == 'public' and method == 'GET' and settings.management_public_read_key:
            key = settings.management_public_read_key
        if owner == 'public' and skill:
            key = settings.management_public_write_key
        if not url or len(key) < 32:
            raise BusinessError('management_not_configured', 503)
        # Fixed configured address; no redirects and no ambient proxy credentials.
        transport = getattr(app.state, 'management_transport', None) if settings.testing else None
        async with httpx.AsyncClient(base_url=url.rstrip('/'), transport=transport,
                                    timeout=httpx.Timeout(50 if probe else 15, connect=3),
                                    trust_env=False, follow_redirects=False) as client:
            try:
                response = await client.request(method, '/internal/manage/v1/' + path, headers={
                    'x-management-key': key, 'x-management-actor': actor, 'x-management-owner': owner}, **kwargs)
            except httpx.HTTPError:
                raise BusinessError('management_result_unknown' if method == 'POST' else 'management_unavailable', 503) from None
        if response.status_code >= 400:
            safe = {403: 'connector_auth_failed', 404: 'not_found', 409: 'record_changed_or_rejected', 422: 'invalid_operation'}
            if probe:
                safe.update({409: 'probe_busy_or_rejected', 429: 'probe_cooldown'})
            raise BusinessError(safe.get(response.status_code, 'management_unavailable'), response.status_code if response.status_code in safe else 502)
        if binary:
            mime = response.headers.get('content-type', '').split(';')[0]
            if mime not in ('image/jpeg', 'image/png', 'image/webp') or len(response.content) > 3 * 1024 * 1024:
                raise BusinessError('management_invalid_response', 502)
            return Response(response.content, media_type=mime)
        try:
            result = response.json()
            if not isinstance(result, dict):
                raise ValueError()
            return result
        except ValueError:
            raise BusinessError('management_invalid_response', 502) from None

    async def sync_ban(actor,target,op,reason):
        public,commercial=await asyncio.gather(
            remote('public',actor,'POST','users/'+target+'/ban',json={'operation_id':op,'reason':reason}),
            service.mirror.ban_subject(target,op),return_exceptions=True)
        ok=lambda value: isinstance(value,dict) and value.get('banned') is True
        with db.transaction() as c:
            previous=c.execute('SELECT state,result FROM admin_operations WHERE operation_id=?',(op,)).fetchone()
            if previous['state']=='applied':
                return json.loads(previous['result'])
            old_result=json.loads(previous['result'])
            public_ok=ok(public) or old_result.get('public_confirmed',False)
            commercial_ok=ok(commercial) or old_result.get('commercial_confirmed',False)
            result={'operation_id':op,'state':'applied' if public_ok and commercial_ok else 'unknown',
                    'business_banned':True,'public_confirmed':public_ok,'commercial_confirmed':commercial_ok}
            finish(c,op,result,clock())
            if result['state']=='applied':
                c.execute("UPDATE entitlements SET status='revoked',updated_at=? WHERE user_id=? AND status<>'revoked'",(clock(),target))
            if result!=old_result:
                db.audit(c,actor,'management.'+result['state'],target,'operation='+op,clock())
        return result

    async def retry_bans():
        rows=db.query("""SELECT operation_id,actor,target,reason FROM admin_operations
            WHERE source='commercial-business' AND resource='customers' AND action='ban'
            AND state IN ('pending','unknown') AND updated_at<=? ORDER BY updated_at LIMIT 5""",(clock()-60,))
        await asyncio.gather(*(sync_ban(r['actor'],r['target'],r['operation_id'],r['reason']) for r in rows))

    app.state.retry_customer_bans=retry_bans

    async def ban_customer(actor,source,data,at):
        target,op=data['target'],data['operation_id']
        if data['values'] or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}',target):
            raise BusinessError('invalid_operation',422)
        if target==actor.removeprefix('admin:'):
            raise BusinessError('cannot_ban_self',409)
        with db.transaction() as c:
            old=journal(c,actor,source,data,at)
            if old and old['state']=='applied':
                return json.loads(old['result'])
            current=business_row(c,'customers',target)
            if not old and data.get('version')!=digest(current):
                raise BusinessError('record_changed',409)
            c.execute('UPDATE users SET banned_at=COALESCE(banned_at,?) WHERE id=?',(at,target))
            c.execute('DELETE FROM sessions WHERE user_id=?',(target,))
            c.execute("UPDATE orders SET error_code='customer_banned' WHERE user_id=? AND status='paid_pending'",(target,))
            if not old:
                db.audit(c,actor,'management.ban',target,'operation='+op,at)
        result=await sync_ban(actor,target,op,data['reason'])
        if result['state']!='applied':
            raise BusinessError('ban_partial_retry_same_operation',503)
        return result

    @app.get('/manage')
    async def console(request: Request):
        who = request.state.user
        if not who or not who['is_admin']:
            return RedirectResponse('/login?next=%2Fmanage&admin=1', 303)
        user(request, True)
        return HTMLResponse((Path(__file__).parent / 'templates' / 'management.html').read_text())

    @app.get('/api/manage/catalog')
    async def catalog(request: Request):
        bot = skill_policy.reader(request, settings)
        who = None if bot else user(request, True)
        sources = []
        for key, (label, owner, resources) in SOURCES.items():
            configured = owner == 'business' or bool(getattr(settings, 'management_' + owner + '_url')
                and len((settings.management_public_read_key if owner=='public' else '')
                        or getattr(settings, 'management_' + owner + '_key')) >= 32)
            sources.append({'id': key, 'label': label, 'configured': configured, 'resources': [{'id': r, 'label': LABELS[r]} for r in resources]})
        if bot:
            return {'sources': sources, 'role': 'ops-reader'}
        skill_operator = skill_policy.is_operator(who, settings)
        return {'sources': sources, 'operator': who['email'], 'csrf_token': request.state.session['csrf'],
                'capabilities': {'exact_operation_status': True,
                                 'skill_policy': True,
                                 'skill_operator': skill_operator,
                                 'skill_qa_seat': skill_operator and settings.management_qa_enabled,
                                 'skill_actions': sorted(key for key in skill_policy.RULES if
                                     not key[0].startswith('public-') or len(settings.management_public_write_key)>=32)
                                     if skill_operator else []}}

    @app.get('/api/manage/{source}/data/{resource}')
    async def listing(request: Request, source: str, resource: str, q: str = '', page: int = 1):
        bot = skill_policy.reader(request, settings)
        actor = 'ops:readonly' if bot else 'admin:' + user(request, True)['id']
        _, owner, _ = route(source, resource)
        if len(q) > 200 or not 1 <= page <= 100000:
            raise BusinessError('invalid_query', 422)
        if owner == 'business':
            result = await asyncio.to_thread(business_list, db, service, resource, q, page)
        else:
            result = await remote(owner, actor, 'GET', 'data/' + resource, params={'q': q, 'page': page})
        if bot:
            result = {**result, 'actions': [], 'create_actions': []}
        return {**result, 'source': source}

    @app.post('/api/manage/{source}/accounts/{target}/health-probe')
    async def account_health_probe(request: Request, source: str, target: str):
        who = user(request, True)
        return await run_health_probe(request, source, target, who)

    @app.post('/api/manage/skill/{source}/accounts/{target}/health-probe')
    async def skill_health_probe(request: Request, source: str, target: str):
        who = user(request, True)
        skill_policy.require_operator(who, settings)
        return await run_health_probe(request, source, target, who)

    async def run_health_probe(request, source, target, who):
        if (source not in ('commercial-pool','public-pool')
                or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',target)):
            raise BusinessError('not_found',404)
        if await body(request) != {}:
            raise BusinessError('invalid_operation',422)
        _, owner, _ = route(source,'accounts')
        result = await remote(owner,'admin:'+who['id'],'POST',
                              f'accounts/{target}/health-probe',probe=True)
        if (result.get('account_id') != target
                or result.get('probe_status') not in ('observed','inconclusive','not_run')
                or not isinstance(result.get('state'),str)
                or not re.fullmatch(r'[a-z_]{1,40}',result['state'])):
            raise BusinessError('management_invalid_response',502)
        fields = ('account_id','state','probe_status','checked_at','page_status',
                  'api_status','signed_in','identity_state','tier_state')
        return JSONResponse({k:result[k] for k in fields if k in result},
                            headers={'Cache-Control':'no-store'})

    @app.get('/api/manage/{source}/operations/{op}')
    async def operation_status(request: Request, source: str, op: str):
        who = user(request, True)
        _, owner, _ = route(source)
        if not re.fullmatch(r'[A-Za-z0-9_-]{16,100}', op):
            raise BusinessError('not_found', 404)
        row = db.one(
            'SELECT operation_id,resource,target,action,state,result,created_at,updated_at '
            'FROM admin_operations WHERE operation_id=? AND actor=? AND source=?',
            (op, 'admin:' + who['id'], source))
        if not row:
            raise BusinessError('not_found', 404)
        result = json.loads(row.pop('result'))
        if owner != 'business' and row['state'] in ('unknown','pending'):
            actor = 'admin:' + who['id']
            try:
                owner_result = await remote(owner, actor, 'GET', f'operations/{op}')
            except BusinessError:
                owner_result = {}
            if (owner_result.get('operation_id')==op
                    and owner_result.get('state') in ('applied','queued')
                    and all(owner_result.get(k)==row[k] for k in ('resource','target','action'))):
                result = {k:owner_result[k] for k in ('operation_id','state','job_id') if k in owner_result}
                with db.transaction() as c:
                    c.execute("UPDATE admin_operations SET state=?,result=?,updated_at=? WHERE operation_id=?"
                              " AND state IN ('unknown','pending')",
                              (result['state'],json.dumps(result),clock(),op))
                    if c.execute('SELECT changes()').fetchone()[0]:
                        db.audit(c,actor,'management.recovered',row['target'],'operation='+op,clock())
                row['state'] = result['state']
        # Owner responses are not an unrestricted read API. Return only
        # the identifiers and confirmation flags needed for reconciliation.
        outcome = {k: result[k] for k in ('job_id', 'target', 'grant_id')
                   if isinstance(result.get(k), str)
                   and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', result[k])}
        outcome.update({k: result[k] for k in ('business_banned','public_confirmed','commercial_confirmed')
                        if type(result.get(k)) is bool})
        if source == 'commercial-business' and row['resource'] == 'orders' and row['action'] == 'reconcile':
            current = db.one('SELECT status,error_code,grant_id FROM orders WHERE id=?', (row['target'],))
            if current:
                outcome['order_state'] = current['status']
                outcome['entitlement_recorded'] = bool(current['grant_id'] and db.one(
                    'SELECT 1 FROM entitlements WHERE grant_id=?', (current['grant_id'],)))
        if source == 'commercial-pool' and 'job_id' in outcome:
            kind = {'accounts': 'imports', 'slots': 'operations'}.get(row['resource'])
            job_id = outcome['job_id']
            if kind and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', job_id):
                try:
                    job = await remote('commercial', 'admin:' + who['id'], 'GET', f'jobs/{kind}/{job_id}')
                    if job.get('id') == job_id:
                        outcome['owner_job'] = {k: job[k] for k in ('state','error','account_id','slot_id')
                            if isinstance(job.get(k), str) and re.fullmatch(r'[A-Za-z0-9_-]{0,128}', job[k])}
                except BusinessError:
                    outcome['owner_job_unavailable'] = True
        return JSONResponse({**row, 'source': source, 'outcome': outcome},
                            headers={'Cache-Control': 'no-store'})

    @app.post('/api/manage/{source}/operations')
    async def mutate(request: Request, source: str):
        return await run_mutation(request, source)

    @app.post('/api/manage/skill/{source}/operations')
    async def skill_mutate(request: Request, source: str):
        return await run_mutation(request, source, skill=True)

    async def run_mutation(request, source, *, skill=False):
        who = user(request, True)
        if skill:
            skill_policy.require_operator(who, settings)
        data = await body(request)
        validate(data)
        if skill:
            skill_policy.validate(source, data)
            if source.startswith('public-') and len(settings.management_public_write_key)<32:
                raise BusinessError('management_public_writer_not_configured',503)
        _, owner, _ = route(source, data['resource'])
        actor, at = 'admin:' + who['id'], clock()
        if owner=='business' and data['resource']=='customers' and data['action']=='ban':
            return await ban_customer(actor,source,data,at)
        if owner == 'business' and data['resource'] != 'entitlements':
            try:
                return await asyncio.to_thread(local_mutation, service, actor, source, data, at, skill=skill)
            except BusinessError as exc:
                if skill and exc.code != 'operation_conflict':
                    with db.transaction() as c:
                        old = journal(c, actor, source, data, at)
                        if not old:
                            finish(c, data['operation_id'], {'operation_id': data['operation_id'],
                                'state': 'rejected', 'error_code': exc.code}, at)
                            db.audit(c, actor, 'management.rejected', data['target'], 'operation=' + data['operation_id'], at)
                raise
        if owner == 'business':
            if data['action'] != 'compensate' or type(data['values'].get('seconds')) is not int or not 0 < data['values']['seconds'] <= 2592000 or type(data['values'].get('expected_expires_at')) is not int:
                raise BusinessError('invalid_compensation', 422)
        with db.transaction() as c:
            old = journal(c, actor, source, data, at)
            if old and old['state'] in ('applied', 'queued', 'rejected'):
                return json.loads(old['result'])
            if old and skill:
                raise BusinessError('management_result_unknown', 503)
            if owner == 'business' and not old:
                current = business_row(c, 'entitlements', data['target'])
                if data.get('version') != digest(current):
                    raise BusinessError('record_changed', 409)
            db.audit(c, actor, 'management.requested', data['target'], 'operation=' + data['operation_id'], at)
        try:
            if owner == 'business':
                await operator.compensate(db, service.mirror, entitlement_id=data['target'], seconds=data['values']['seconds'], reference=data['operation_id'], actor=actor, reason=data['reason'], at=at, expected_expires_at=data['values']['expected_expires_at'])
                result = {'operation_id': data['operation_id'], 'state': 'applied'}
            else:
                result = await remote(owner, actor, 'POST', 'skill/operations' if skill else 'operations',
                                      skill=skill, json=data)
                if skill:
                    if result.get('operation_id')!=data['operation_id'] or result.get('state') not in ('applied','queued'):
                        raise BusinessError('management_result_unknown',503)
                    result = {k: result[k] for k in ('operation_id','state','job_id','target')
                              if isinstance(result.get(k),str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}',result[k])}
        except Exception as exc:
            rejected = isinstance(exc, BusinessError) and 400 <= exc.status < 500
            with db.transaction() as c:
                if not skill or c.execute("SELECT state FROM admin_operations WHERE operation_id=?",(data['operation_id'],)).fetchone()[0]=='pending':
                    finish(c, data['operation_id'], {'operation_id': data['operation_id'], 'state': 'rejected' if rejected else 'unknown'}, clock())
                db.audit(c, actor, 'management.unconfirmed', data['target'], 'operation=' + data['operation_id'], clock())
            if isinstance(exc, BusinessError):
                raise
            raise BusinessError('management_result_unknown', 503) from None
        with db.transaction() as c:
            finish(c, data['operation_id'], result, clock())
            db.audit(c, actor, 'management.' + result['state'], data['target'], 'operation=' + data['operation_id'], clock())
        return result

    @app.get('/api/manage/{source}/feedback/{ticket}')
    async def feedback_detail(request: Request, source: str, ticket: str):
        who = user(request, True)
        _, owner, _ = route(source, 'feedback')
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', ticket):
            raise BusinessError('not_found', 404)
        return await remote(owner, 'admin:' + who['id'], 'GET', 'feedback/' + ticket)

    @app.post('/api/manage/commercial-pool/access/{grant_id}/entry')
    async def access_entry(request: Request, grant_id: str):
        who = user(request, True)
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', grant_id):
            raise BusinessError('not_found', 404)
        origin = settings.mirror_entry_origin.rstrip('/')
        if urlsplit(origin).scheme != 'https' or not urlsplit(origin).hostname:
            raise BusinessError('management_not_configured', 503)
        result = await remote('commercial', 'admin:' + who['id'], 'POST', 'access/' + grant_id + '/entry')
        ticket = result.get('ticket', '')
        if not re.fullmatch(r'[A-Za-z0-9_-]{16,128}', ticket):
            raise BusinessError('management_invalid_response', 502)
        return {'entry_url': origin + '/enter?' + urlencode({'t': ticket})}

    @app.get('/api/manage/{source}/feedback-images/{image_id}')
    async def feedback_image(request: Request, source: str, image_id: str):
        who = user(request, True)
        _, owner, _ = route(source, 'feedback')
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', image_id):
            raise BusinessError('not_found', 404)
        return await remote(owner, 'admin:' + who['id'], 'GET', 'feedback-images/' + image_id, binary=True)
