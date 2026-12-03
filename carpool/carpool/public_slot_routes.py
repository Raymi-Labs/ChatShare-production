"""Authenticated compact slot workspace; no credential-bearing GET responses."""
import secrets
from urllib.parse import urlencode
from fastapi import HTTPException,Request
from fastapi.responses import HTMLResponse,JSONResponse,RedirectResponse
from . import public_slots as fleet, clock, admins, csrf, pool_admin

ERRORS={
 'slot_busy':'该槽位已有操作正在处理，请等待结果。','slot_changed':'槽位状态已变化，请刷新后重试。',
 'proxy_format':'代理格式无法识别。请使用 SOCKS5 链接或展开填写；不接受歧义字段和私有地址。',
 'tier_in_use':'槽位内仍有此档位账号，不能移除该允许档位。','exclusive_in_use':'独占槽位只能保留一个账号。',
 'confirmation_required':'请确认已了解此次操作的影响。','slot_not_empty':'请先移除账号并确认没有运行任务，再删除槽位。',
 'pause_first':'请先停用该槽位。','account_must_be_paused':'请先暂停该账号，再移除或转移。',
 'account_busy':'该账号仍有任务，不能移除或转移。','import_busy':'槽位中仍有导入任务，请等待结束。',
 'name_invalid':'请填写 1–80 字的槽位名称。','tier_invalid':'请选择允许的档位。',
 'runtime_not_ready':'运行环境尚未就绪，请查看操作结果后重试。','egress_probe_failed':'代理出口检测失败，未发布新配置。',
 'controller_failed':'运行环境操作未完成，原始配置已保留，请重试或查看诊断。',
 'slot_operation_failed':'操作未完成，请检查运行环境与代理后重试。',
}

def install(app,db,templates,authenticate,protect):
    @app.get('/admin/slots')
    async def page(request:Request):
        await authenticate(request)
        sid=request.query_params.get('slot','');q=request.query_params.get('q','').strip()[:80]
        def read(c):
            rows=[]
            for r in c.execute("SELECT * FROM public_slots WHERE state<>'deleted' ORDER BY created_at,slot_id"):
                row=fleet.public(dict(r));row.update(fleet.impact_on(c,r['slot_id']))
                snap=c.execute('SELECT exit_ip,proxy_timezone,chrome_ready,last_synced_at FROM slot_snapshots WHERE slot_id=?',(r['slot_id'],)).fetchone()
                row.update(dict(snap) if snap else {})
                if not q or q.casefold() in (row['name']+' '+row['slot_id']).casefold():rows.append(row)
            selected=next((r for r in rows if r['slot_id']==sid),None)
            accounts=[dict(r) for r in c.execute('SELECT account_id,upstream_email,tier,status,revision FROM accounts WHERE slot_id=? ORDER BY tier,account_id',(sid,))] if selected else []
            detached=[dict(r) for r in c.execute("SELECT account_id,upstream_email,tier FROM accounts WHERE slot_id='' AND status='off'")]
            ops=[dict(r) for r in c.execute('SELECT id,slot_id,action,state,error,created_at FROM public_slot_operations '+('WHERE slot_id=? ' if selected else '')+'ORDER BY created_at DESC LIMIT 20',(sid,) if selected else ())]
            return dict(proxies=[{'id':r['egress_id'],'label':r['label'],'address':fleet.masked_proxy(r['url'])} for r in c.execute("SELECT egress_id,label,url FROM egress WHERE state='active'")],slots=rows,selected=selected,accounts=accounts,detached=detached,operations=ops,pending=any(o['state'] in ('queued','running') for o in ops))
        data=await db.read(read);code=request.query_params.get('error','')
        data.update(csrf_token=csrf.token_for(request.cookies.get(admins.COOKIE,'')),request_key=secrets.token_hex(20),query=q,
            error=ERRORS.get(code,'操作未完成，请刷新核对状态。' if code else ''),messages=ERRORS)
        return HTMLResponse(templates.get_template('public_slots.html').render(**data))

    @app.post('/admin/slots')
    async def create(request:Request):
        who=await authenticate(request);form=await protect(request)
        try:
            proxy=str(form.get('proxy_url','')).strip()
            if not proxy and form.get('proxy_host'):
                from urllib.parse import quote
                host=str(form['proxy_host']);host='['+host+']' if ':' in host and not host.startswith('[') else host
                auth=quote(str(form.get('proxy_user','')),safe='')+':'+quote(str(form.get('proxy_password','')),safe='')+'@' if form.get('proxy_user') else ''
                proxy='socks5h://'+auth+host+':'+str(form.get('proxy_port',''))
            row=await db.run(lambda c:fleet.create_on(c,who.admin_id,str(form.get('request_key','')),str(form.get('name','')),form.getlist('tiers'),form.get('exclusive')=='yes',proxy,clock.now(),str(form.get('proxy_ref',''))))
            return RedirectResponse('/admin/slots?'+urlencode({'slot':row['slot_id']}),303)
        except ValueError as e:
            code=str(e) if str(e) in ERRORS else 'request_invalid'
            return RedirectResponse('/admin/slots?'+urlencode({'error':code}),303)

    @app.post('/admin/slots/{sid}/{action}')
    async def action(request:Request,sid:str,action:str):
        who=await authenticate(request);form=await protect(request)
        try:
            revision=int(str(form.get('revision','')))
            if action=='remove-account':
                if form.get('confirmed')!='yes':raise ValueError('confirmation_required')
                await db.run(lambda c:fleet.remove_account_on(c,sid,str(form.get('account_id','')),who.admin_id,revision,clock.now()))
            else:
                payload=dict(form);payload['tiers']=form.getlist('tiers');payload['exclusive']=form.get('exclusive')=='yes'
                await db.run(lambda c:fleet.change_on(c,sid,who.admin_id,str(form.get('request_key','')),revision,action,payload,clock.now()))
            query={'slot':sid}
        except ValueError as e:query={'slot':sid,'error':str(e) if str(e) in ERRORS else 'request_invalid'}
        return RedirectResponse('/admin/slots?'+urlencode(query),303)

    @app.get('/internal/pool/settings')
    async def pool_settings_get(request:Request):
        await authenticate(request)
        data=await db.read(lambda c:pool_admin.get_settings_on(c))
        return JSONResponse(data)

    @app.put('/internal/pool/settings')
    async def pool_settings_put(request:Request):
        await authenticate(request)
        body=await request.json()
        at=clock.now()
        errors={}
        for key,value in body.items():
            try:
                await db.run(lambda c,k=key,v=str(value):pool_admin.set_setting_on(c,k,v,at))
            except ValueError as e:
                errors[key]=str(e)
        if errors:
            raise HTTPException(422,detail=errors)
        data=await db.read(lambda c:pool_admin.get_settings_on(c))
        return JSONResponse(data)

    @app.get('/internal/pool/status')
    async def pool_status(request:Request):
        await authenticate(request)
        data=await db.read(lambda c:pool_admin.pool_status_on(c))
        return JSONResponse(data)

    @app.post('/internal/pool/proxies')
    async def proxy_add(request:Request):
        await authenticate(request)
        body=await request.json()
        at=clock.now()
        try:
            row=await db.run(lambda c:pool_admin.add_proxy_on(c,str(body.get('url','')),str(body.get('exit_ip','')),at))
        except ValueError as e:
            raise HTTPException(422,detail=str(e))
        return JSONResponse(row,status_code=201)

    @app.post('/internal/pool/proxies/{proxy_id}/mark-dead')
    async def proxy_mark_dead(request:Request,proxy_id:str):
        await authenticate(request)
        at=clock.now()
        try:
            await db.run(lambda c:pool_admin.mark_dead_on(c,proxy_id,at))
        except ValueError as e:
            raise HTTPException(404,detail=str(e))
        return JSONResponse({'proxy_id':proxy_id,'state':'dead'})

    @app.get('/internal/pool/proxies')
    async def proxy_list(request:Request):
        await authenticate(request)
        rows=await db.read(lambda c:pool_admin.list_proxies_on(c))
        return JSONResponse(rows)
