"""Versioned administrator connector. No credential reads and no arbitrary SQL.

Protocol twin: public carpool.management. Keep protocol tests identical across
owners; domain operations deliberately stay in each owning service.
"""
import asyncio
import hashlib
import hmac
import json
import os
import re

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response

from . import admin, audit, clock
from . import public_benefit as pb
from . import public_slots as fleet
from . import public_st_import as st

RESOURCES = {
    'accounts': ('accounts', 'account_id', 'account_id,upstream_email,tier,purpose,status,slot_id,slot_state,revision,updated_at,note', '账号', ['state', 'note', 'repair', 'detach']),
    'slots': ('public_slots', 'slot_id', 'slot_id,name,tiers,exclusive,state,revision,error,updated_at', '槽位', ['settings', 'pause', 'resume', 'probe', 'retry', 'proxy', 'delete']),
    'proxies': ('egress', 'egress_id', 'egress_id,label,state,exit_ip,timezone,max_accounts,created_at', '代理', []),
    'tasks': ('pb_tasks', 'task_id', 'task_id,lease_id,kind,state,started_at,finished_at,conversation_id', '任务', ['abandon']),
    'imports': ('chrome_imports', 'id', 'id,account_id,slot_id,tier,state,created_at,expires_at', '导入记录', []),
    'operations': ('public_slot_operations', 'id', 'id,slot_id,action,state,created_at', '槽位操作', []),
    'audit': ('management_operations', 'operation_id', 'operation_id,actor,resource,target,action,reason,created_at', '管理审计', []),
    'legacy-audit': ('audit_events', 'id', 'id,actor,action,target,created_at', '历史审计', []),
    'health': ('account_health', 'account_id', 'account_id,state,page_status,api_status,signed_in,exit_ip,checked_at,last_ok_at', '账号健康', []),
    'leases': ('pb_leases', 'lease_id', 'lease_id,account_id,tier,created_at,activity_at,expires_at,released_at,release_reason', '席位记录', []),
}
LOGS = ('(SELECT * FROM log_events ORDER BY at DESC,id DESC LIMIT 10000)', 'id', 'id,at,request_id,trace_id,event,status,duration_ms,error_class,account_id,slot_id', '诊断日志（最近 10000 条）', [])
FEEDBACK = ('pb_feedback', 'id', 'id,status,is_test,description,created_at,updated_at,resolved_at', '反馈', ['status'])


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def available_proxy(c, values, excluding=''):
    raw = values.get('proxy_url', '')
    if values.get('proxy_ref'):
        row = c.execute("SELECT url FROM egress WHERE egress_id=? AND state='active'", (values['proxy_ref'],)).fetchone()
        if not row:
            raise HTTPException(409, 'proxy_missing')
        raw = row[0]
    normalized = fleet.parse_proxy(raw)
    for row in c.execute("SELECT slot_id,proxy_url FROM public_slots WHERE state<>'deleted' AND slot_id<>?", (excluding,)):
        try:
            same = fleet.parse_proxy(row['proxy_url']) == normalized
        except ValueError:
            same = row['proxy_url'] == raw
        if same:
            raise HTTPException(409, 'proxy_already_bound')


def catalog(c):
    result = dict(RESOURCES)
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pb_feedback'").fetchone():
        result['feedback'] = FEEDBACK
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pb_queue'").fetchone():
        result['queue'] = ('pb_queue', 'id', 'id,email,tier,state,created_at,expires_at,account_id,mail_attempts,mail_sent', '候补队列', ['cancel'])
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='commerce_inventory'").fetchone():
        result['inventory'] = ('accounts', 'account_id', 'account_id,upstream_email,tier,purpose,status,revision,serving_revision,updated_at', '商业库存', ['policy'])
        result['access'] = ("(SELECT g.grant_id,g.client_id,g.subject_ref,l.tier,l.expires_at,l.released_at FROM access_grants g JOIN pb_leases l ON l.lease_id=g.grant_id WHERE g.client_id LIKE 'local-admin:%')", 'grant_id', 'grant_id,client_id,subject_ref,tier,expires_at,released_at', '独立授权', ['revoke'])
    else:
        # Public leases expire by activity, not the commercial fixed expiry.
        table, pk, columns, label, actions = result['leases']
        result['leases'] = (table, pk, columns.replace(',expires_at', ''), label, actions)
    return result


def row_on(c, resource, target):
    spec = catalog(c).get(resource)
    if not spec:
        raise HTTPException(404, 'resource_missing')
    table, pk, columns, _, _ = spec
    row = c.execute(f'SELECT {columns} FROM {table} WHERE {pk}=?', (target,)).fetchone()
    if row is None:
        raise HTTPException(404, 'target_missing')
    return dict(row)


def list_on(c, resource, q, page):
    spec = LOGS if resource == 'logs' else catalog(c).get(resource)
    if not spec:
        raise HTTPException(404, 'resource_missing')
    table, pk, columns, label, actions = spec
    names = columns.split(',')
    where = ' WHERE ' + ' OR '.join(f'CAST({col} AS TEXT) LIKE ? ESCAPE \'\\\'' for col in names) if q else ''
    pattern = '%' + q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
    args = [pattern] * len(names) if q else []
    total = c.execute(f'SELECT COUNT(*) FROM {table}' + where, args).fetchone()[0]
    ordering = ('created_at DESC,' if 'created_at' in names else 'at DESC,' if 'at' in names else '') + pk + ' DESC'
    rows = [dict(r) for r in c.execute(f'SELECT {columns} FROM {table}' + where + f' ORDER BY {ordering} LIMIT 50 OFFSET ?', (*args, (page - 1) * 50))]
    for row in rows:
        row['_version'] = digest(row)
        row['_id'] = str(row[pk])
        if resource == 'inventory':
            from . import commerce
            policy = c.execute('SELECT pool_policy FROM commerce_policies WHERE account_id=?', (row[pk],)).fetchone()
            row['pool_policy'] = policy[0] if policy else 'unassigned'
            row['occupied'] = commerce.occupied_on(c, row[pk], clock.now())
            row['pending_tasks'] = commerce.tasks_pending_on(c, row[pk])
            row['enrolled'] = bool(c.execute('SELECT 1 FROM commerce_inventory WHERE account_id=?', (row[pk],)).fetchone())
    if resource == 'inventory':
        names += ['pool_policy', 'occupied', 'pending_tasks', 'enrolled']
    return dict(resource=resource, label=label, columns=names, rows=rows, total=total, page=page, page_size=50, actions=actions)


def mutate_on(c, actor, data, at):
    op, resource, target, action = (data.get(k, '') for k in ('operation_id', 'resource', 'target', 'action'))
    reason = data.get('reason', '')
    if not all(isinstance(v, str) for v in (op, resource, target, action, reason)) or not re.fullmatch(r'[a-zA-Z0-9_-]{16,100}', op) or not 1 <= len(reason.strip()) <= 300 or len(target) > 128:
        raise HTTPException(422, 'invalid_operation')
    fingerprint = digest(data)
    old = c.execute('SELECT * FROM management_operations WHERE operation_id=?', (op,)).fetchone()
    if old:
        if old['actor'] != actor or old['fingerprint'] != fingerprint:
            raise HTTPException(409, 'operation_conflict')
        return json.loads(old['result'])
    values = data.get('values', {})
    if not isinstance(values, dict):
        raise HTTPException(422, 'invalid_values')
    for name, value in values.items():
        if name not in ('exclusive', 'is_test', 'tiers', 'minutes') and not isinstance(value, str):
            raise HTTPException(422, 'invalid_values')
    if 'tiers' in values and (not isinstance(values['tiers'], list) or not all(isinstance(t, str) for t in values['tiers'])):
        raise HTTPException(422, 'invalid_values')
    current = None
    if target:
        current = row_on(c, resource, target)
        if data.get('version') != digest(current):
            raise HTTPException(409, 'record_changed')
    result = {'operation_id': op, 'state': 'applied'}
    if resource == 'accounts' and action in ('import', 'repair'):
        if action == 'repair' and not current:
            raise HTTPException(422, 'target_required')
        row = st.create_on(c, actor, actor, values.get('session_token', ''), op, at,
                           target, current['slot_id'] if current else values.get('slot_id', ''),
                           current['tier'] if current else values.get('tier', 'plus'), repair=action == 'repair')
        result.update(state='queued', job_id=row['id'])
    elif resource == 'accounts' and action in ('state', 'note', 'detach') and current:
        if action == 'note':
            note = values.get('note', '')
            if not isinstance(note, str) or len(note) > 500:
                raise HTTPException(422, 'invalid_note')
            c.execute('UPDATE accounts SET note=?,revision=revision+1,updated_at=? WHERE account_id=?', (note, at, target))
        elif action == 'detach':
            if 'inventory' in catalog(c):
                from . import commerce
                if commerce.occupied_on(c, target, at) or commerce.tasks_pending_on(c, target):
                    raise HTTPException(409, 'account_occupied')
            fleet.remove_account_on(c, current['slot_id'], target, actor, current['revision'], at)
        else:
            state = values.get('state')
            if state not in ('active', 'paused', 'off'):
                raise HTTPException(422, 'invalid_state')
            if state != 'active' and c.execute("SELECT 1 FROM pb_tasks t JOIN pb_leases l USING(lease_id) WHERE l.account_id=? AND t.state='running'", (target,)).fetchone():
                raise HTTPException(409, 'account_busy')
            if state == 'active':
                slot = c.execute('SELECT state FROM public_slots WHERE slot_id=?', (current['slot_id'],)).fetchone()
                if not slot or slot['state'] != 'ready' or current['slot_state'] != 'ready':
                    raise HTTPException(409, 'slot_not_ready')
            admin.set_account_state_on(c, target, state, actor, at)
            c.execute('UPDATE accounts SET revision=revision+1,updated_at=? WHERE account_id=?', (at, target))
    elif resource == 'slots' and action == 'create' and not target:
        available_proxy(c, values)
        row = fleet.create_on(c, actor, op, values.get('name', ''), values.get('tiers', []), values.get('exclusive') is True, values.get('proxy_url', ''), at, values.get('proxy_ref', ''))
        result.update(state='queued', target=row['slot_id'])
    elif resource == 'slots' and current and action in RESOURCES['slots'][4]:
        if action == 'proxy':
            available_proxy(c, values, target)
        values = {**values, 'confirmed': 'yes'}
        job = fleet.change_on(c, target, actor, op, current['revision'], action, values, at)
        result.update(state='queued', job_id=job)
    elif resource == 'proxies' and action == 'create' and not target:
        proxy = fleet.parse_proxy(values.get('proxy_url', ''))
        result['target'] = admin.add_egress_on(c, proxy, values.get('label', ''), 1, actor, at)
    elif resource == 'tasks' and action == 'abandon' and current:
        pb.abandon_unknown_on(c, target, current['started_at'], actor, reason, at)
    elif resource == 'feedback' and action == 'status' and current:
        state = values.get('status')
        flag = values.get('is_test')
        if state not in ('new', 'working', 'resolved') or type(flag) is not bool:
            raise HTTPException(422, 'invalid_feedback')
        c.execute('UPDATE pb_feedback SET status=?,is_test=?,updated_at=?,resolved_at=? WHERE id=?',
                  (state, int(flag), at, (current['resolved_at'] or at) if state == 'resolved' else None, target))
    elif resource == 'queue' and action == 'cancel' and current:
        from . import public_queue
        public_queue.cancel_on(c, target, at)
    elif resource == 'inventory' and action == 'policy' and current:
        from . import commerce
        if values.get('pool_policy') not in ('unassigned', *commerce.SHARED):
            raise HTTPException(422, 'invalid_policy')
        commerce.set_policy_on(c, target, values['pool_policy'], at)
        c.execute('UPDATE accounts SET revision=revision+1,updated_at=? WHERE account_id=?', (at, target))
    elif resource == 'access' and 'access' in catalog(c):
        from . import access
        if action == 'create' and not target:
            minutes = values.get('minutes')
            subject = values.get('subject_ref', '')
            if type(minutes) is not int or not 1 <= minutes <= 43200 or not 1 <= len(subject) <= 128:
                raise HTTPException(422, 'invalid_grant')
            grant = access.create_on(c, 'local-admin:' + actor, subject, values.get('tier'), at + minutes * 60, op, at)
            result['target'] = grant['grant_id']
        elif action == 'revoke' and current and current['client_id'].startswith('local-admin:'):
            access.revoke_on(c, current['client_id'], target, at)
        else:
            raise HTTPException(422, 'unsupported_action')
    else:
        raise HTTPException(422, 'unsupported_action')
    # Body and tokens never enter audit; fingerprint only binds the replay.
    audit.record_on(c, actor, 'management.' + action, target or result.get('target', ''), 'operation=' + op, at)
    c.execute('INSERT INTO management_operations VALUES (?,?,?,?,?,?,?,?,?,?)',
              (op, actor, resource, target, action, reason, fingerprint, json.dumps(result), at, digest(current) if current else ''))
    return result


def install(app, db, *, owner, key=None, runtime_actions=None):
    key = os.environ.get('CHATSHARE_MANAGEMENT_KEY', '') if key is None else key
    read_key = os.environ.get('CHATSHARE_MANAGEMENT_READ_KEY', '')
    probe_key = os.environ.get('CHATSHARE_ACCOUNT_HEALTH_PROBE_KEY', '')
    runtime_actions = set(os.environ.get('CHATSHARE_MANAGEMENT_RUNTIME_ACTIONS', '').split(',')) if runtime_actions is None else set(runtime_actions)

    def authenticate(request, *, probe=False, read=False):
        expected = probe_key if probe and probe_key else key
        presented = request.headers.get('x-management-key', '').encode()
        matched = lambda value: len(value)>=32 and hmac.compare_digest(presented,value.encode())
        if not matched(expected) and not (read and not probe and matched(read_key)):
            raise HTTPException(403)
        if request.headers.get('x-management-owner') != owner:
            raise HTTPException(409, 'wrong_owner')
        actor = request.headers.get('x-management-actor', '')
        if not re.fullmatch(r'[A-Za-z0-9:_-]{1,100}', actor):
            raise HTTPException(403)
        return actor

    if owner == 'public':
        probe_lock = asyncio.Lock()

        @app.post('/internal/manage/v1/accounts/{target}/health-probe')
        async def health_probe(request: Request, target: str):
            from . import health, public_health
            actor = authenticate(request, probe=True)
            if not actor.startswith('admin:'):
                raise HTTPException(403)
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', target):
                raise HTTPException(404)
            if probe_lock.locked():
                raise HTTPException(409, 'probe_busy')

            def snapshot(c):
                row = c.execute("SELECT status,revision, (SELECT max(version) FROM account_credentials"
                                " WHERE account_id=?) FROM accounts WHERE account_id=?",
                                (target,target)).fetchone()
                return tuple(row) if row else None

            def begin(c):
                at = clock.now()
                row = snapshot(c)
                if not row:
                    raise HTTPException(404)
                if row[0] != 'active' or row[2] is None:
                    return None, 'paused' if row[0] != 'active' else 'no_credential'
                if not health.writes_allowed():
                    return None, 'health_read_only'
                if c.execute("SELECT 1 FROM audit_events WHERE action='health.manual_probe' AND target=?"
                             " AND created_at>? LIMIT 1", (target,at-60)).fetchone():
                    raise HTTPException(429, 'probe_cooldown')
                audit.record_on(c,actor,'health.manual_probe',target,'',at)
                return row, ''

            async with probe_lock:
                before, skipped = await db.run(begin)
                if skipped:
                    return {'account_id':target,'state':skipped,'probe_status':'not_run'}
                try:
                    async with asyncio.timeout(43):
                        state = await public_health.probe_once(db,target,on_cadence=False,
                            guard=lambda c: snapshot(c) == before and health.writes_allowed())
                except TimeoutError:
                    return {'account_id':target,'state':'probe_failed','probe_status':'inconclusive'}
                return {'account_id':target,'state':state,'checked_at':clock.now(),
                        'probe_status':'inconclusive' if state in ('unknown','probe_failed','absent',
                            'account_changed',health.READ_ONLY) else 'observed'}

        @app.post('/internal/manage/v1/users/{subject}/ban')
        async def ban_public_subject(subject: str, request: Request):
            from . import public_signin
            actor=authenticate(request)
            try:
                body=await request.json()
            except ValueError:
                raise HTTPException(422) from None
            if (not public_signin.SUBJECT.fullmatch(subject) or not isinstance(body,dict)
                    or set(body)!={'operation_id','reason'}
                    or not isinstance(body['operation_id'],str)
                    or not re.fullmatch(r'[A-Za-z0-9_-]{16,100}',body['operation_id'])
                    or not isinstance(body['reason'],str) or not 1<=len(body['reason'].strip())<=300):
                raise HTTPException(422)
            released=await db.run(lambda c: public_signin.ban_on(
                c,subject,actor,body['operation_id'],body['reason'],clock.now()))
            return {'banned':True,'released':released}

    @app.get('/internal/manage/v1/catalog')
    async def capabilities(request: Request):
        authenticate(request,read=True)
        return await db.read(lambda c: {'resources': [{'id': k, 'label': s[3]} for k, s in {**catalog(c), 'logs': LOGS}.items()]})

    @app.get('/internal/manage/v1/data/{resource}')
    async def listing(request: Request, resource: str, q: str = '', page: int = 1):
        authenticate(request,read=True)
        if len(q) > 200 or not 1 <= page <= 100000:
            raise HTTPException(422)
        if resource == 'logs':
            from .observability.storage import store_for
            return await store_for(db).db.read(lambda c: list_on(c, resource, q, page))
        result = await db.read(lambda c: list_on(c, resource, q, page))
        result['create_actions'] = []
        if resource == 'accounts':
            if 'browser' in runtime_actions:
                result['create_actions'] = ['import']
            else:
                result['actions'] = [a for a in result['actions'] if a != 'repair']
                result['capability_note'] = '尚未接通此号池的凭据验证 worker，暂不接受 ST 导入。'
        if resource == 'slots':
            if 'slots' in runtime_actions:
                result['create_actions'] = ['create']
            else:
                result['actions'] = []
                result['capability_note'] = '槽位运行控制未接通，仅显示当前记录。'
        if resource in ('proxies', 'access'):
            result['create_actions'] = ['create']
        if not key or not hmac.compare_digest(request.headers.get('x-management-key','').encode(),key.encode()):
            result['actions'] = []
            result['create_actions'] = []
        return result

    @app.post('/internal/manage/v1/operations')
    async def mutate(request: Request):
        actor = authenticate(request)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 75000:
                raise HTTPException(413)
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError()
        except ValueError:
            raise HTTPException(422, 'invalid_json') from None
        if data.get('resource') == 'slots' and 'slots' not in runtime_actions:
            raise HTTPException(409, 'runtime_not_configured')
        if data.get('resource') == 'accounts' and data.get('action') in ('import', 'repair') and 'browser' not in runtime_actions:
            raise HTTPException(409, 'runtime_not_configured')
        try:
            return await db.run(lambda c: mutate_on(c, actor, data, clock.now()))
        except (ValueError, pb.Denied):
            # Existing domain exceptions can embed inputs; never return them.
            return JSONResponse({'detail': 'domain_rejected'}, 409)

    @app.get('/internal/manage/v1/feedback/{ticket}')
    async def feedback_detail(request: Request, ticket: str):
        authenticate(request,read=True)
        def read(c):
            if 'feedback' not in catalog(c):
                raise HTTPException(404)
            row = row_on(c, 'feedback', ticket)
            row['images'] = [r[0] for r in c.execute('SELECT id FROM pb_feedback_images WHERE ticket_id=?', (ticket,))]
            return row
        return await db.read(read)

    @app.post('/internal/manage/v1/access/{grant_id}/entry')
    async def access_entry(request: Request, grant_id: str):
        actor = authenticate(request)
        if owner != 'commercial':
            raise HTTPException(404)
        from . import access
        def issue(c):
            row = row_on(c, 'access', grant_id)
            ticket = access.ticket_on(c, row['client_id'], grant_id, clock.now())
            audit.record_on(c, actor, 'management.access.entry', grant_id, 'issued', clock.now())
            return {'ticket': ticket}
        return await db.run(issue)

    @app.get('/internal/manage/v1/feedback-images/{image_id}')
    async def feedback_image(request: Request, image_id: str):
        authenticate(request,read=True)
        def read(c):
            if 'feedback' not in catalog(c):
                raise HTTPException(404)
            return c.execute('SELECT mime,data FROM pb_feedback_images WHERE id=?', (image_id,)).fetchone()
        row = await db.read(read)
        if not row or row['mime'] not in ('image/jpeg', 'image/png', 'image/webp'):
            raise HTTPException(404)
        return Response(row['data'], media_type=row['mime'], headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})
