"""Versioned integration API and independent operator entry; no business callbacks."""
import hashlib
import hmac
import logging
import secrets
import sqlite3
from html import escape
from urllib.parse import urlencode

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from . import access, admins, clock, commerce, csrf
from .tracecontext import REQUEST_ID


class GrantRequest(BaseModel):
    model_config=ConfigDict(extra='forbid')
    subject_ref: str=Field(min_length=1,max_length=128)
    tier: str=Field(pattern='^(free|plus|pro)$')
    expires_at: int=Field(gt=0)
    request_key: str=Field(min_length=16,max_length=128)


class Renewal(BaseModel):
    model_config=ConfigDict(extra='forbid')
    expected_expires_at:int=Field(gt=0)
    expires_at:int=Field(gt=0)


class ReservationRequest(BaseModel):
    model_config=ConfigDict(extra='forbid')
    subject_ref:str=Field(min_length=1,max_length=128)
    tier:str=Field(pattern='^(plus|pro)$')
    pool_policy:str=Field(pattern='^(shared_5|shared_3|exclusive)$')
    duration_seconds:int=Field(gt=0)
    request_key:str=Field(min_length=16,max_length=128)

class ActivationRequest(BaseModel):
    model_config=ConfigDict(extra='forbid')
    request_key:str=Field(min_length=16,max_length=128)

class CommerceRenewal(ActivationRequest):
    duration_seconds:int=Field(gt=0)
    expected_expires_at:int=Field(gt=0)

class Compensation(ActivationRequest):
    seconds:int=Field(gt=0,le=2592000)
    expected_expires_at:int=Field(gt=0)
    operator:str=Field(min_length=1,max_length=128)
    reason:str=Field(min_length=1,max_length=500)

def public_commerce(result):
    return {k:v for k,v in result.items() if k not in ('account_id','client_id','subject_ref')}


def install(app,db,origin,mirror_origin,clients=None):
    clients=clients or {}
    for cid,cfg in clients.items():
        if (not isinstance(cid,str) or not cid or cid.startswith('local-admin:') or not isinstance(cfg,dict)
            or not isinstance(cfg.get('secret'),str) or len(cfg['secret'])<32
            or type(cfg.get('max_ttl')) is not int or cfg['max_ttl']<=0
            or not isinstance(cfg.get('tiers'),list) or not cfg['tiers']
            or not set(cfg['tiers'])<={'free','plus','pro'}):
            raise ValueError('invalid integration client configuration')

    def client(request):
        cid=request.headers.get('x-mirror-client','')
        cfg=clients.get(cid)
        raw=request.headers.get('authorization','')
        if not cfg or not hmac.compare_digest(hashlib.sha256(raw.encode()).digest(),hashlib.sha256(('Bearer '+cfg['secret']).encode()).digest()):raise HTTPException(401)
        return cid,cfg

    async def rejected_selection(request, client_id, stage, evidence):
        # The selection transaction has rolled back. Keep its bounded metadata
        # under the trusted request number without committing any allocation.
        rid = getattr(request.state, 'request_id', '')
        if not REQUEST_ID.fullmatch(rid):
            return
        try:
            await db.run(lambda c: commerce.record_selection_on(
                c, client_id, rid, stage, evidence, clock.now()))
        except sqlite3.Error:
            logging.getLogger(__name__).warning("selection_audit_unavailable request_id=%s", rid)

    async def operator(request):
        who=await db.run(lambda c:admins.session_resolve_on(c,request.cookies.get(admins.COOKIE,''),clock.now()))
        if who is None:raise HTTPException(401)
        return who

    @app.middleware('http')
    async def grant_ids(request,call_next):
        # Logging v2: tell the business site which account/seat/slot served a
        # grant call, so its single request line carries them. Ids only.
        response=await call_next(request)
        gid=request.path_params.get('gid') if hasattr(request,'path_params') else None
        parts=request.url.path.split('/')
        if gid is None and len(parts)>3 and parts[1]=='v1' and parts[2]=='grants':gid=parts[3]
        if gid and response.status_code<500:
            def ids(c):
                return c.execute('SELECT l.account_id,l.owner_id,a.slot_id FROM pb_leases l JOIN accounts a USING(account_id) WHERE l.lease_id=?',(gid,)).fetchone()
            try:row=await db.read(ids)
            except Exception:row=None
            if row:
                response.headers['x-cs-account-id']=str(row['account_id'])[:64]
                response.headers['x-cs-seat']=f"pb-{row['owner_id']}"
                response.headers['x-cs-slot-id']=str(row['slot_id'] or '')[:64]
        return response

    @app.get('/v1/capabilities')
    async def capabilities(request:Request):
        _,cfg=client(request)
        return {'tiers':cfg['tiers'],'max_ttl':cfg['max_ttl'],'entry_ticket_ttl':60}

    @app.get('/v1/capacity')
    async def capacity(request:Request):
        cid,cfg=client(request)
        tier=request.query_params.get('tier');policy=request.query_params.get('pool_policy')
        if tier or policy:
            if tier not in cfg['tiers']:raise HTTPException(403)
            try:return await db.read(lambda c:commerce.capacity_on(c,cid,tier,policy,clock.now()))
            except ValueError as e:raise HTTPException(422,str(e)) from None
        from . import public_benefit as runtime
        rows=await db.read(lambda c:runtime.capacity_on(c))
        return {'tiers':{tier:{'available_accounts':rows[tier]['total']} for tier in cfg['tiers']}}

    @app.post('/v1/reservations')
    async def reserve(request:Request,body:ReservationRequest):
        cid,cfg=client(request)
        if body.tier not in cfg['tiers'] or body.duration_seconds>cfg['max_ttl']:raise HTTPException(403)
        try:return public_commerce(await db.run(lambda c:commerce.reserve_on(c,client_id=cid,at=clock.now(),**body.model_dump())))
        except commerce.SelectionSoldOut as error:
            await rejected_selection(request, cid, 'reserve_refused', error.evidence)
            raise
        except ValueError as e:raise HTTPException(409,str(e)) from None

    @app.get('/v1/reservations/{rid}')
    async def reservation(request:Request,rid:str):
        cid,_=client(request)
        return public_commerce(await db.read(lambda c:commerce.get_reservation_on(c,cid,rid,clock.now())))

    @app.delete('/v1/reservations/{rid}')
    async def cancel_reservation(request:Request,rid:str):
        cid,_=client(request)
        return public_commerce(await db.run(lambda c:commerce.cancel_on(c,cid,rid,clock.now())))

    @app.post('/v1/reservations/{rid}/activate')
    async def activate_reservation(request:Request,rid:str,body:ActivationRequest):
        cid,cfg=client(request)
        r=await db.read(lambda c:commerce.get_reservation_on(c,cid,rid,clock.now()))
        if r['tier'] not in cfg['tiers'] or r['duration_seconds']>cfg['max_ttl']:raise HTTPException(403)
        try:return public_commerce(await db.run(lambda c:commerce.activate_on(c,client_id=cid,reservation_id=rid,request_key=body.request_key,at=clock.now())))
        except commerce.ActivationPending:raise HTTPException(503,'activation_pending',headers={'Retry-After':'30'}) from None
        except commerce.SelectionSoldOut as error:
            await rejected_selection(request, cid, 'activate_refused', error.evidence)
            raise
        except ValueError as e:raise HTTPException(409,str(e)) from None

    @app.post('/v1/grants/{gid}/renew')
    async def commercial_renew(request:Request,gid:str,body:CommerceRenewal):
        cid,cfg=client(request);at=clock.now()
        g=await db.read(lambda c:commerce.grant_on(c,cid,gid))
        if g['tier'] not in cfg['tiers'] or max(at,g['expires_at'])+body.duration_seconds>at+cfg['max_ttl']:raise HTTPException(403)
        try:return public_commerce(await db.run(lambda c:commerce.renew_on(c,client_id=cid,grant_id=gid,at=at,**body.model_dump())))
        except ValueError as e:raise HTTPException(409,str(e)) from None

    @app.post('/v1/grants/{gid}/renewal-reservations')
    async def reserve_renewal(request:Request,gid:str,body:CommerceRenewal):
        cid,cfg=client(request);at=clock.now()
        g=await db.read(lambda c:commerce.grant_on(c,cid,gid))
        if g['tier'] not in cfg['tiers'] or max(at,g['expires_at'])+body.duration_seconds>at+cfg['max_ttl']:raise HTTPException(403)
        try:return public_commerce(await db.run(lambda c:commerce.reserve_renewal_on(c,client_id=cid,grant_id=gid,at=at,**body.model_dump())))
        except ValueError as e:raise HTTPException(409,str(e)) from None

    @app.post('/v1/grants/{gid}/compensate')
    async def compensate(request:Request,gid:str,body:Compensation):
        cid,cfg=client(request)
        g=await db.read(lambda c:commerce.grant_on(c,cid,gid))
        if g['tier'] not in cfg['tiers']:raise HTTPException(403)
        try:return public_commerce(await db.run(lambda c:commerce.compensate_on(c,client_id=cid,grant_id=gid,at=clock.now(),max_ttl=cfg['max_ttl'],**body.model_dump())))
        except ValueError as e:raise HTTPException(409,str(e)) from None

    @app.post('/v1/grants')
    async def create(request:Request,body:GrantRequest):
        cid,cfg=client(request);at=clock.now()
        if body.tier not in cfg['tiers'] or body.expires_at>at+cfg['max_ttl']:raise HTTPException(403)
        try:return await db.run(lambda c:access.create_on(c,cid,body.subject_ref,body.tier,body.expires_at,body.request_key,at))
        except ValueError as e:raise HTTPException(409,str(e)) from None

    @app.get('/v1/grants/{gid}')
    async def get(request:Request,gid:str):
        cid,_=client(request)
        def read(c):
            if c.execute('SELECT 1 FROM commerce_grants WHERE grant_id=?',(gid,)).fetchone():return public_commerce(commerce.grant_on(c,cid,gid))
            return access.get_on(c,cid,gid)
        return await db.read(read)

    @app.get('/v1/grants/{gid}/renewal-availability')
    async def renewal_availability(request:Request,gid:str):
        cid,_=client(request)
        return await db.read(lambda c: public_commerce(commerce.renewal_availability_on(c,cid,gid,clock.now())))

    @app.get('/v1/grants/{gid}/health')
    async def grant_health(request:Request,gid:str):
        cid,_=client(request)
        return await db.read(lambda c:access.health_on(c,cid,gid,clock.now()))

    @app.put('/v1/grants/{gid}')
    async def renew(request:Request,gid:str,body:Renewal):
        cid,cfg=client(request);at=clock.now()
        if body.expires_at>at+cfg['max_ttl']:raise HTTPException(403)
        grant=await db.read(lambda c:access.get_on(c,cid,gid))
        if grant['tier'] not in cfg['tiers']:raise HTTPException(403)
        try:return await db.run(lambda c:access.renew_on(c,cid,gid,body.expected_expires_at,body.expires_at,at))
        except ValueError as e:raise HTTPException(409,str(e)) from None

    @app.post('/v1/grants/{gid}/entry')
    async def entry(request:Request,gid:str):
        cid,_=client(request)
        ticket=await db.run(lambda c:access.ticket_on(c,cid,gid,clock.now()))
        return {'entry_url':mirror_origin+'/enter?'+urlencode({'t':ticket})}

    @app.post('/v1/subjects/{subject}/ban')
    async def ban_subject(request:Request,subject:str,body:ActivationRequest):
        cid,_=client(request)
        if not subject or len(subject)>128:raise HTTPException(422)
        try:return await db.run(lambda c:commerce.ban_subject_on(c,cid,subject,body.request_key,clock.now()))
        except ValueError:raise HTTPException(409) from None

    @app.delete('/v1/grants/{gid}')
    async def revoke(request:Request,gid:str):
        cid,_=client(request)
        return await db.run(lambda c:access.revoke_on(c,cid,gid,clock.now()))

    @app.get('/v1/grants/{gid}/renewals/{request_key}')
    async def renewal_result(request:Request,gid:str,request_key:str):
        cid,_=client(request)
        def lookup(c):
            access.get_on(c,cid,gid)
            row=c.execute("SELECT result_json FROM commerce_requests WHERE client_id=? AND kind='renew' AND request_key=? AND result_id=?",(cid,request_key,gid)).fetchone()
            if not row:raise HTTPException(404,'renewal_not_processed')
            import json
            return public_commerce(json.loads(row['result_json']))
        return await db.read(lookup)

    @app.get('/admin/commerce')
    async def commerce_form(request:Request):
        await operator(request)
        def inventory(c):
            rows=[];at=clock.now()
            for r in c.execute('SELECT a.account_id,a.tier,p.pool_policy,i.account_id AS enrolled FROM accounts a LEFT JOIN commerce_policies p USING(account_id) LEFT JOIN commerce_inventory i USING(account_id) ORDER BY a.account_id'):
                aid=r['account_id'];d=dict(r)
                d['occupied']=commerce.occupied_on(c,aid,at)
                d['pending']=commerce.tasks_pending_on(c,aid)
                d['reserved']=c.execute("SELECT COUNT(*) FROM commerce_reservations WHERE account_id=? AND state='reserved' AND reserved_until>?",(aid,at)).fetchone()[0]
                d['active']=c.execute('SELECT COUNT(*) FROM pb_leases WHERE account_id=? AND released_at IS NULL AND expires_at>?',(aid,at)).fetchone()[0]
                d['retained']=d['occupied']-d['reserved']-d['active']
                if d['pool_policy'] in commerce.SHARED and not d['occupied'] and not d['pending']:d['pool_policy']=None
                row=c.execute(commerce.serviceability.SELECT+' WHERE a.account_id=?',(aid,)).fetchone()
                d['ready']=commerce.serviceability.eligible(row,at=at)
                rows.append(d)
            return rows
        rows=await db.read(inventory)
        token=escape(csrf.token_for(request.cookies.get(admins.COOKIE,'')),quote=True)
        content=[]
        for r in rows:
            aid=escape(r['account_id'],quote=True)
            options=''.join('<option value="'+v+'"'+(' selected' if (r['pool_policy'] or 'unassigned')==v else '')+'>'+v+'</option>' for v in ('unassigned',*commerce.SHARED))
            content.append('<form method="post"><input type="hidden" name="csrf_token" value="'+token+'"><input type="hidden" name="account_id" value="'+aid+'"><strong>'+aid+' / '+escape(r['tier'])+'</strong><span> 当前：'+escape(r['pool_policy'] or ('unassigned' if r['enrolled'] else 'legacy'))+'；有效 '+str(r['active'])+' / 保留 '+str(r['retained'])+' / 预占 '+str(r['reserved'])+'；'+('运行环境可售' if r['ready'] else '运行环境不可售')+('；任务收尾中' if r['pending'] and not r['occupied'] else '')+'</span><select name="pool_policy">'+options+'</select><button>设置库存状态</button></form>')
        return HTMLResponse('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>商业商品池</title><link rel="stylesheet" href="/static/public_admin.css"><header><a href="/admin">镜像后台</a></header><main><h1>商业商品池</h1><p>空账号保持未分配，首笔预占锁定三人车或五人车，同车型优先填满。占用含有效权益、到期保留和预占；任务收尾期间不能改型。独享停止新售，历史权益保持原承诺。</p>'+''.join(content)+'</main></html>')

    @app.post('/admin/commerce')
    async def commerce_policy(request:Request):
        await operator(request)
        if request.headers.get('origin')!=origin:raise HTTPException(403)
        form=await request.form()
        if not hmac.compare_digest(csrf.token_for(request.cookies.get(admins.COOKIE,'')),str(form.get('csrf_token',''))):raise HTTPException(403)
        if str(form.get('pool_policy','')) not in ('unassigned',*commerce.SHARED):raise HTTPException(409,'product_retired')
        try:await db.run(lambda c:commerce.set_policy_on(c,str(form.get('account_id','')),str(form.get('pool_policy','')),clock.now()))
        except ValueError as e:raise HTTPException(409,str(e)) from None
        return RedirectResponse('/admin/commerce',303)

    @app.get('/admin/access')
    async def access_form(request:Request):
        await operator(request)
        token=escape(csrf.token_for(request.cookies.get(admins.COOKIE,'')),quote=True)
        key=secrets.token_hex(20)
        return HTMLResponse('''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>独立使用授权</title><link rel="stylesheet" href="/static/public_admin.css"><header><a href="/admin">镜像后台</a></header><main><h1>独立使用授权</h1><p>到期立即停止读取。后台任务继续有界收尾。</p><form method="post"><input type="hidden" name="csrf_token" value="'''+token+'''"><input type="hidden" name="request_key" value="'''+key+'''"><label>使用者标识<input required name="subject_ref" maxlength="128"></label><label>档位<select name="tier"><option>free</option><option>plus</option><option>pro</option></select></label><label>授权分钟数<input type="number" name="minutes" min="1" max="43200" value="60" required></label><button>创建授权并进入镜像</button></form></main></html>''')

    @app.post('/admin/access')
    async def local_entry(request:Request):
        who=await operator(request)
        if request.headers.get('origin')!=origin:raise HTTPException(403)
        form=await request.form()
        expected=csrf.token_for(request.cookies.get(admins.COOKIE,''))
        if not hmac.compare_digest(expected,str(form.get('csrf_token',''))):raise HTTPException(403)
        try:
            minutes=int(str(form.get('minutes','')))
            if not 1<=minutes<=43200:raise ValueError()
            at=clock.now()
            body=GrantRequest(subject_ref=str(form.get('subject_ref','')),tier=str(form.get('tier','')),expires_at=at+minutes*60,request_key=str(form.get('request_key','')))
        except ValueError:raise HTTPException(422) from None
        cid='local-admin:'+who.admin_id
        def issue(c):
            grant=access.create_on(c,cid,body.subject_ref,body.tier,body.expires_at,body.request_key,at)
            return access.ticket_on(c,cid,grant['grant_id'],at)
        try:ticket=await db.run(issue)
        except ValueError as e:raise HTTPException(409,str(e)) from None
        return RedirectResponse(mirror_origin+'/enter?'+urlencode({'t':ticket}),303)
