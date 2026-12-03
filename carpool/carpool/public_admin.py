"""Small admin surface bound to the public application's database only."""
import asyncio
import hashlib
import hmac
import secrets

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import admin, admins, clock, csrf, limits, serviceability
from . import public_benefit as pb
from . import public_st_import as st


def install(app, db, templates, origin):
    limiter = limits.Limiter()
    from . import public_slots as fleet

    async def authenticate(request):
        who = await db.run(lambda c: admins.session_resolve_on(c, request.cookies.get(admins.COOKIE, ''), clock.now()))
        if who is None:
            raise HTTPException(401)
        return who

    async def protect(request, *, login=False):
        if request.headers.get('origin') != origin:
            raise HTTPException(403)
        form = await request.form()
        if not login:
            expected = csrf.token_for(request.cookies.get(admins.COOKIE, ''))
            if not expected or not hmac.compare_digest(expected, str(form.get('csrf_token', ''))):
                raise HTTPException(403)
        return form

    @app.get('/admin/login')
    async def signin():
        return HTMLResponse(templates.get_template('public_admin.html').render(login=True))

    @app.post('/admin/login')
    async def login(request: Request):
        form = await protect(request, login=True)
        username, password = str(form.get('username', ''))[:80], str(form.get('password', ''))[:200]
        ip = hashlib.sha256((request.client.host if request.client else 'unknown').encode()).hexdigest()
        if not limiter.check('admin-login', ip).ok or not limiter.check('admin-login-user', ip + ':' + username).ok:
            raise HTTPException(429)
        who = await db.run(lambda c: admins.verify_on(c, username, password))
        if who is None:
            raise HTTPException(401, '登录信息无效')
        sid = await db.run(lambda c: admins.session_create_on(c, who.admin_id, request.headers.get('user-agent', ''), ip, clock.now()))
        limiter.forget('admin-login', ip)
        response = RedirectResponse('/admin', status_code=303)
        response.set_cookie(admins.COOKIE, sid, secure=True, httponly=True, samesite='lax', path='/', max_age=admins.SESSION_DAYS * clock.DAY)
        return response

    @app.get('/admin')
    async def dashboard(request: Request):
        who = await authenticate(request)
        def snapshot(c):
            available = {r['account_id'] for r in c.execute(serviceability.SELECT)
                         if r['tier'] in ('free', 'plus', 'pro') and r['purpose'] != 'off'
                         and serviceability.eligible(r)}
            rows = [dict(r) for r in c.execute(
                '''SELECT a.account_id,a.tier,a.status,a.revision,a.slot_id,a.upstream_email,h.state AS health,h.checked_at
                FROM accounts a LEFT JOIN account_health h USING(account_id)
                ORDER BY a.tier,a.account_id''')]
            for row in rows:
                row['available'] = row['account_id'] in available
            sessions = [dict(r) for r in c.execute(
                "SELECT l.owner_id,l.account_id,l.tier,l.activity_at,t.kind,COUNT(t.task_id) AS running "
                "FROM pb_leases l LEFT JOIN pb_tasks t ON t.lease_id=l.lease_id AND t.state='running' "
                "WHERE l.released_at IS NULL GROUP BY l.lease_id,t.kind ORDER BY l.activity_at DESC LIMIT 100")]
            return dict(capacity=pb.capacity_on(c), accounts=rows, sessions=sessions,
                queue_mail_failed=c.execute("SELECT count(*) FROM pb_queue WHERE state IN ('pending','waiting','reserved') AND mail_kind<>'' AND mail_sent IS NULL AND mail_attempts>=5 AND mail_locked<=?",(clock.now(),)).fetchone()[0],
                feedback_new=c.execute("SELECT COUNT(*) FROM pb_feedback WHERE status='new'").fetchone()[0],
                leases=c.execute('SELECT COUNT(*) FROM pb_leases WHERE released_at IS NULL').fetchone()[0],
                tasks=c.execute("SELECT COUNT(*) FROM pb_tasks WHERE state='running'").fetchone()[0])
        data = await db.read(snapshot)
        from .observability.storage import store_for
        writer = store_for(db)
        reference = request.query_params.get('ref', '').strip()[:80]
        def diagnostics(c):
            return [dict(r) for r in c.execute(
                'SELECT at,request_id,trace_id,event,status,duration_ms,error_class '
                'FROM log_events ' + ('WHERE request_id=? OR trace_id=? ' if reference else '') +
                'ORDER BY id DESC LIMIT 50', (reference, reference) if reference else ())]
        data['events'] = await writer.db.read(diagnostics)
        data['reference'] = reference
        def imports_snapshot(c):
            slots = st.slots_on(c, clock.now())
            available = [s for s in slots if s['available']]
            suggested = min(available, key=lambda s:(s['account_count']+s['pending_count'],s['slot_id']))['slot_id'] if available else ''
            rows = [dict(r) for r in c.execute(
                "SELECT i.id,i.slot_id,i.state,i.error,i.created_at FROM chrome_imports i "
                "JOIN public_st_requests r ON r.import_id=i.id WHERE r.admin_id=? ORDER BY i.created_at DESC LIMIT 20", (who.admin_id,))]
            return dict(slots=[{k:s[k] for k in ('slot_id','account_count','pending_count','available')} for s in slots],
                        suggested=suggested, imports=rows)
        data.update(await db.read(imports_snapshot))
        selected=request.query_params.get('slot','')
        data['selected_slot']=selected
        data['import_slots']=await db.read(lambda c:[fleet.public(dict(r)) for r in c.execute("SELECT * FROM public_slots WHERE state='ready' ORDER BY slot_id")])
        data['selected_tiers']=next((r['tiers'] for r in data['import_slots'] if r['slot_id']==selected),['free','plus','pro'])
        data['request_key'] = secrets.token_hex(20)
        data['update_account'] = request.query_params.get('update', '')[:100]
        data['repair'] = request.query_params.get('repair') == '1'
        if data['repair']:
            target = next((a for a in data['accounts'] if a['account_id'] == data['update_account']), None)
            if not target:
                raise HTTPException(404)
            data['selected_slot'] = target['slot_id']
            data['selected_tiers'] = [target['tier']]
        code = request.query_params.get('error','')[:80]
        data['import_error'] = {
            'session_invalid': 'ST 输入格式不符合要求，尚未验证账号有效性',
            'session_empty': '未收到 ST，请粘贴完整的 ST 值后重试',
            'session_length': 'ST 长度不符合要求，请确认复制了完整的 ST 值',
            'session_format': 'ST 输入格式不符合要求：请粘贴完整 ST 值，或包含 sessionToken 的单个会话 JSON；不要一次粘贴多个账号',
            'slot_unavailable': '暂无可用槽位，请检查槽位状态',
            'request_invalid': '提交标识无效，请刷新页面后重试',
            'account_must_be_paused': '更新前请先暂停该账号',
            'account_busy': '该账号仍有任务，暂时不能转移；失登请使用修复登录',
            'repair_binding_changed': '修复只允许原账号、原档位和原槽位代理；配置已变化时请刷新后重试',
            'import_unavailable': '导入记录已不可用，请刷新后重试',
        }.get(code, '提交被拒绝，请查看诊断记录' if code else '')
        key = request.query_params.get('import', '')[:64]
        data['pending'] = any(r['id']==key and r['state'] not in ('committed','failed','expired','cancelled') for r in data['imports'])
        data['import_focus'] = key
        data['updated_at'] = clock.now()
        return HTMLResponse(templates.get_template('public_admin.html').render(**data,
            csrf_token=csrf.token_for(request.cookies.get(admins.COOKIE, ''))))

    @app.post('/admin/imports')
    async def import_st(request: Request):
        who = await authenticate(request)
        if int(request.headers.get('content-length', '0')) > 75000:
            raise HTTPException(413)
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 75000:
                raise HTTPException(413)
        request._body = bytes(body)
        form = await protect(request)
        try:
            row = await db.run(lambda c: st.create_on(c, who.admin_id,
                request.cookies.get(admins.COOKIE, ''), str(form.get('session_token','')),
                str(form.get('request_key','')), clock.now(), str(form.get('account_id','')), str(form.get('slot_id','')), str(form.get('tier','plus')), repair=str(form.get('repair','')) == '1'))
        except ValueError as exc:
            code = str(exc) if str(exc) in ('session_invalid','slot_unavailable','request_invalid',
                    'account_must_be_paused','account_busy','repair_binding_changed','import_unavailable','exclusive_in_use') else 'import_rejected'
            if code == 'session_invalid':
                code = st.input_error(str(form.get('session_token', ''))) or code
            from .logging import event
            from .observability.storage import store_for
            await asyncio.to_thread(store_for(db).submit, event(
                'admin', 'admin.action', ok=0, error_class='invalid_request', error_raw=code,
                method='POST', path='/admin/imports', detail='ST import rejected before allocation: '+code))
            ref = request.state.request_id
            return RedirectResponse('/admin?error='+code+'&ref='+ref+'#import', status_code=303)
        return RedirectResponse('/admin?import='+row['id']+'#import', status_code=303)

    @app.post('/admin/accounts/{account_id}/state')
    async def state(request: Request, account_id: str):
        who = await authenticate(request)
        form = await protect(request)
        value = str(form.get('state', ''))
        try:
            revision = int(str(form.get('revision', '')))
        except ValueError:
            raise HTTPException(422)
        if value not in ('active', 'paused', 'off'):
            raise HTTPException(422)
        def change(c):
            row = c.execute('SELECT revision FROM accounts WHERE account_id=?', (account_id,)).fetchone()
            if row is None:
                raise HTTPException(404)
            if row['revision'] != revision:
                raise HTTPException(409, '账号状态已变化，请刷新后重试')
            if value=='active':
                slot=c.execute("SELECT p.state,a.slot_state FROM accounts a JOIN public_slots p ON p.slot_id=a.slot_id WHERE a.account_id=?",(account_id,)).fetchone()
                if slot and (slot['state']!='ready' or slot['slot_state']!='ready'):
                    raise HTTPException(409,'请先恢复槽位并验证账号身份')
            admin.set_account_state_on(c, account_id, value, who.email, clock.now())
            c.execute('UPDATE accounts SET revision=revision+1,updated_at=? WHERE account_id=?', (clock.now(), account_id))
        await db.run(change)
        return RedirectResponse('/admin', status_code=303)

    @app.post('/admin/logout')
    async def logout(request: Request):
        who = await authenticate(request)
        await protect(request)
        await db.run(lambda c: admins.session_revoke_on(c, request.cookies.get(admins.COOKIE, ''), who.admin_id, clock.now()))
        response = RedirectResponse('/admin/login', status_code=303)
        response.delete_cookie(admins.COOKIE, path='/')
        return response

    from .public_slot_routes import install as install_slots
    install_slots(app,db,templates,authenticate,protect)

    from .public_task_routes import install as install_tasks
    install_tasks(app, db, templates, authenticate, protect)
