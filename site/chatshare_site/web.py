"""Commercial HTTP surface. No prototype bypasses or upstream credential access."""
import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import reqlog, requestctx, tracecontext
from .adapters import MirrorClient, MirrorError, SMTPMailer
from .catalog import SALE_POLICIES
from .config import Settings
from .payment_query import event as payment_event
from .service import BusinessError, Service

ROOT=Path(__file__).resolve().parent
CONTENT=json.loads((ROOT/'content.json').read_text())
COOKIE='chatshare_session'

async def body(request):
    raw=await request.body()
    if len(raw)>65536:raise BusinessError('request_too_large',413)
    try:
        value=await request.json() if 'application/json' in request.headers.get('content-type','') else dict(await request.form())
        if not isinstance(value,dict):raise ValueError()
        return value
    except Exception:raise BusinessError('invalid_request')

def create_app(settings=None,*,mirror=None,mailer=None,clock=None,payment_query=None):
    cfg=Settings.load(settings);clock=clock or (lambda:int(time.time()))
    owns_mirror=mirror is None;mirror=mirror or MirrorClient(cfg);mailer=mailer or SMTPMailer(cfg)
    service=Service(cfg,mirror,mailer,clock,payment_query=payment_query)
    async def background(operation):
        while True:
            await asyncio.sleep(max(5,cfg.reconcile_interval))
            try:await operation()
            except Exception:logging.getLogger('chatshare_site').warning('reconciliation_cycle_failed')
    @asynccontextmanager
    async def lifespan(app):
        workers=[asyncio.create_task(background(op)) for op in
                 (service.reconcile_pending,service.reconcile_payments,service.campaign.reconcile,
                  app.state.retry_customer_bans)] if not cfg.testing else []
        yield
        for worker in workers:
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):await worker
        if owns_mirror:await mirror.close()
    app=FastAPI(lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)
    app.state.service=service;app.state.settings=cfg
    templates=Jinja2Templates(directory=str(ROOT/'templates'))
    templates.env.filters['money']=lambda cents:f'{int(cents)/100:.2f}'
    templates.env.filters['datetime']=lambda ts:time.strftime('%Y-%m-%d %H:%M UTC',time.gmtime(ts)) if ts else '尚未开通'
    templates.env.filters['beijing']=lambda ts:time.strftime('%Y-%m-%d %H:%M 北京时间',time.gmtime(ts+8*3600)) if ts else '待确认'
    templates.env.filters['beijing_input']=lambda ts:time.strftime('%Y-%m-%dT%H:%M:%S',time.gmtime(ts+8*3600)) if ts else ''
    templates.env.globals['now']=clock
    from chatshare_site import asset_hash as _asset_hash
    templates.env.globals['asset_hash']=_asset_hash
    static=ROOT/'static'
    if static.is_dir():app.mount('/static',StaticFiles(directory=static),name='static')

    @app.middleware('http')
    async def guard(request,call_next):
        # Request number: adopt only from the edge (it sets X-CS-Edge-Trusted after mTLS); otherwise mint.
        incoming={k.lower():v for k,v in request.headers.items()}
        chosen=tracecontext.inbound(incoming,incoming.get('x-cs-edge-trusted','')=='1')
        request.state.request_id=chosen.request_id;rid_token=requestctx.set_request_id(chosen.request_id)
        started=time.monotonic();response=None;up_token=reqlog.begin()
        try:
            try:response=await _guarded(request,call_next)
            except Exception as exc:
                # Handled here, inside this middleware, so the error page, the
                # X-Request-ID header and the request log line share one number.
                logging.getLogger('chatshare_site').error('unhandled_exception type=%s request_id=%s',type(exc).__name__,chosen.request_id)
                response=await error_response(request,500,'internal_error')
        finally:
            requestctx.reset(rid_token)
            reqlog.request(request,response.status_code if response is not None else 500,int((time.monotonic()-started)*1000));reqlog.end(up_token)
        for k,v in tracecontext.response_headers(chosen.request_id):response.headers[k.decode()]=v.decode()
        return response
    async def _guarded(request,call_next):
        if request.headers.get('content-length','').isdigit() and int(request.headers['content-length'])>65536:return JSONResponse({'error':'request_too_large'},413)
        ops_reader='x-chatshare-ops-reader' in request.headers
        if ops_reader and (request.method!='GET' or not re.fullmatch(
                r'/api/manage/(?:catalog|[a-z-]+/data/[a-z-]+)',request.url.path)):
            return await error_response(request,403,'forbidden')
        passive=ops_reader or request.url.path=='/healthz' or request.url.path.startswith('/static/') or request.url.path in ('/payments/epay/notify','/pay/epay/notify')
        if passive:session,token,new={'user_id':None,'csrf':''},'',False
        else:session,token,new=service.session(request.cookies.get(COOKIE))
        request.state.session=session;request.state.cookie_token=token;request.state.new_cookie=new
        request.state.user=active_identity(session['user_id'])
        if session['user_id'] in skill_identities and not skill_policy.session_path(request.method, request.url.path):
            return await error_response(request,403,'forbidden')
        try:
            if request.method not in ('GET','HEAD','OPTIONS') and request.url.path not in ('/payments/epay/notify','/pay/epay/notify'):
                origin=request.headers.get('origin')
                if origin and origin.rstrip('/')!=cfg.base_url.rstrip('/'):raise BusinessError('origin_rejected',403)
                provided=request.headers.get('x-csrf-token')
                if not provided and 'application/x-www-form-urlencoded' in request.headers.get('content-type',''):
                    from urllib.parse import parse_qs
                    data=parse_qs((await request.body()).decode('utf8'))
                    provided=data.get('csrf_token',[''])[0]
                if not provided or not secrets.compare_digest(provided,session['csrf']):raise BusinessError('csrf_rejected',403)
            response=await call_next(request)
        except BusinessError as exc:response=await error_response(request,exc.status,exc.code)
        if request.state.new_cookie:
            response.set_cookie(COOKIE,request.state.cookie_token,httponly=True,secure=cfg.secure_cookies,samesite='lax',max_age=30*86400,path='/')
        response.headers['X-Content-Type-Options']='nosniff';response.headers.setdefault('Referrer-Policy','strict-origin' if request.url.path=='/public-signin' and cfg.public_signin_origin else 'same-origin');response.headers['X-Frame-Options']='DENY'
        form_dest=cfg.public_signin_origin if request.url.path=='/public-signin' and cfg.public_signin_origin else cfg.epay_url.rstrip('/')
        response.headers['Content-Security-Policy']="default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self' "+form_dest
        if not request.url.path.startswith('/static/'):response.headers['Cache-Control']='no-store'
        if cfg.secure_cookies:response.headers['Strict-Transport-Security']='max-age=31536000'
        return response

    @app.exception_handler(BusinessError)
    async def business_error(request,exc):
        if exc.code=='login_required' and not request.url.path.startswith('/api/') and request.method=='GET':
            from urllib.parse import quote
            return RedirectResponse('/login?next='+quote(request.url.path+('?' + request.url.query if request.url.query else ''),safe=''),303)
        return await error_response(request,exc.status,exc.code)
    @app.exception_handler(StarletteHTTPException)
    async def http_error(request,exc):
        return await error_response(request,exc.status_code,{404:'not_found',405:'method_not_allowed'}.get(exc.status_code,'http_error'))

    def wants_html(request):
        if request.url.path.startswith(('/api/','/pay/epay/notify','/payments/epay/notify','/healthz','/static/')):return False
        accept=request.headers.get('accept','')
        return request.method in ('GET','HEAD') and ('text/html' in accept or '*/*' in accept or not accept)
    async def error_response(request,status,code):
        rid=getattr(request.state,'request_id','') or requestctx.peek()
        message=ERRORS.get(code,PAGE_ERRORS.get(status,('',''))[1] or '请求未能完成，请稍后重试。')
        if not wants_html(request):
            return JSONResponse({'error':code,'message':message,'request_id':rid},status)
        title,default=PAGE_ERRORS.get(status,PAGE_ERRORS[500])
        try:
            return await page(request,'error.html',{'status':status,'error_status':status,'title':title,'message':ERRORS.get(code) or default,'request_id':rid,'page_title':f'{status} · ChatShare'},status_code=status)
        except Exception:
            # Rendering must not hide the number: fall back to a minimal page.
            from html import escape
            return HTMLResponse(f'<!doctype html><meta charset=utf-8><title>{status}</title><h1>{escape(title)}</h1><p>错误编号：<code data-request-id>{escape(rid)}</code></p><p><a href="/">返回首页</a></p>',status)
    def user(request,admin=False):
        u=request.state.user
        if not u:raise BusinessError('login_required',401)
        if admin and not u['is_admin']:raise BusinessError('forbidden',403)
        return u
    from . import skill_policy
    disabled_identities=cfg.identity_ids(cfg.management_disabled_identity_ids)
    skill_identities=cfg.identity_ids(cfg.management_skill_operator_ids)
    def active_identity(uid):
        return None if uid in disabled_identities else service.user(uid)
    def renew_session(request,uid):
        if uid in disabled_identities:raise BusinessError('forbidden',403)
        token=service.authenticate(request.state.session,uid)
        request.state.cookie_token=token;request.state.new_cookie=True
        request.state.session=service.session(token)[0];request.state.user=service.user(uid)
    def safe_user(u):return {k:u[k] for k in ('id','email','is_admin')} if u else None
    def session_data(request):return {'user':safe_user(request.state.user),'csrf_token':request.state.session['csrf']}
    def audit(actor,action,obj,reason):
        with service.db.transaction() as c:service.db.audit(c,actor,action,obj,reason,clock())

    from . import qa_management
    qa_management.install(app,cfg,user,body,audit)

    @app.get('/healthz')
    async def healthz():
        service.db.one('SELECT 1 AS ok');return {'status':'ok','service':'chatshare-site'}
    @app.get('/api/session')
    async def get_session(request:Request):return session_data(request)
    @app.post('/api/auth/code')
    async def send_code(request:Request):
        data=await body(request)
        await service.send_code(data.get('email',''),data.get('purpose',''),request.client.host if request.client else 'unknown')
        return {'message':'如邮箱符合要求，验证码将发送至该邮箱。'}
    @app.post('/api/auth/register')
    async def register(request:Request):
        data=await body(request);uid=service.register(data.get('email',''),data.get('password',''),data.get('code',''))
        renew_session(request,uid);return session_data(request)
    @app.post('/api/auth/login')
    async def login(request:Request):
        data=await body(request);uid=service.login(data.get('email',''),data.get('password'),data.get('code'),request.client.host if request.client else 'unknown')
        renew_session(request,uid);return session_data(request)
    @app.post('/api/auth/reset')
    async def reset(request:Request):
        data=await body(request);service.reset(data.get('email',''),data.get('password',''),data.get('code',''));return {'message':'密码已重设，请重新登录。'}
    @app.post('/api/auth/logout')
    async def logout(request:Request):
        with service.db.transaction() as c:c.execute('DELETE FROM sessions WHERE token_hash=?',(request.state.session['token_hash'],))
        if request.state.user:service.audit('user:'+request.state.user['id'],'logout','user',request.state.user['id'])
        s,t,_=service.session(None);request.state.session=s;request.state.cookie_token=t;request.state.new_cookie=True;request.state.user=None
        return session_data(request)
    @app.get('/api/products')
    async def products():return {'products':service.catalog()}
    @app.get('/api/capacity')
    async def capacity(request:Request):
        tier=request.query_params.get('tier','plus');policy=request.query_params.get('pool_policy','shared_5')
        if tier not in ('plus','pro') or policy not in SALE_POLICIES:raise BusinessError('invalid_product')
        try:return await mirror.capacity(tier,policy)
        except Exception:raise BusinessError('mirror_unavailable',503)
    @app.post('/api/orders')
    async def create_order(request:Request):
        u=user(request);data=await body(request)
        o=await service.create_order(u['id'],data.get('product_id',''),data.get('request_key',''),data.get('renew_grant_id'),data.get('campaign_version'),data.get('expected_price'))
        return {'order':service.order_view(o)}
    @app.get('/api/orders')
    async def list_orders(request:Request):return {'orders':service.orders(user(request)['id'])}
    @app.get('/api/orders/{oid}')
    async def get_order(request:Request,oid:str):return {'order':service.order_view(service.order(user(request)['id'],oid))}
    @app.post('/api/orders/{oid}/cancel')
    async def cancel_order(request:Request,oid:str):return {'order':service.order_view(await service.cancel_order(user(request)['id'],oid))}
    @app.get('/api/entitlements')
    async def entitlements(request:Request):return {'entitlements':await with_health(user(request)['id'])}
    @app.get('/api/entitlements/{eid}/entry')
    async def api_entry(request:Request,eid:str):return await checked_entry(request,eid)
    @app.post('/api/entitlements/{eid}/entry')
    async def api_entry_post(request:Request,eid:str):return await checked_entry(request,eid)
    async def checked_entry(request,eid):
        result=await service.entry(user(request)['id'],eid)
        url=result.get('entry_url','');parts=urlsplit(url)
        expected=urlsplit(cfg.mirror_entry_origin or cfg.mirror_url)
        if parts.scheme!='https' and not cfg.testing:raise BusinessError('invalid_entry_url',502)
        if not parts.hostname or (cfg.mirror_entry_origin and parts.netloc!=expected.netloc):raise BusinessError('invalid_entry_url',502)
        return {'entry_url':url}
    @app.post('/enter/{eid}')
    async def enter(request:Request,eid:str):return RedirectResponse((await checked_entry(request,eid))['entry_url'],303)
    @app.post('/api/profile')
    async def save_profile(request:Request):
        u=user(request);data=await body(request);language=data.get('language','zh-CN');theme=data.get('theme','system')
        if language not in ('zh-CN','en') or theme not in ('light','dark','system'):raise BusinessError('invalid_preferences')
        with service.db.transaction() as c:c.execute('UPDATE users SET preferences=? WHERE id=?',(json.dumps(dict(language=language,theme=theme)),u['id']))
        return {'preferences':dict(language=language,theme=theme)}
    @app.api_route('/pay/epay/notify',methods=['GET','POST'])
    @app.api_route('/payments/epay/notify',methods=['GET','POST'])
    async def notify(request:Request):
        try:
            pairs=list(request.query_params.multi_items()) if request.method=='GET' else list((await request.form()).multi_items())
            if len(pairs)>32 or len({k for k,v in pairs})!=len(pairs):
                payment_event('callback.rejected',reason='duplicate_or_excess_fields')
                raise BusinessError('payment_rejected')
            await service.payment(dict(pairs));return PlainTextResponse('success')
        except BusinessError:return PlainTextResponse('fail',400)
    @app.get('/pay/epay/return')
    @app.get('/payments/epay/return')
    async def payment_return(request:Request):
        oid=request.query_params.get('out_trade_no','')
        if not request.state.user:return RedirectResponse('/login',303)
        service.order(request.state.user['id'],oid)
        return RedirectResponse('/orders/'+oid,303)

    @app.post('/api/orders/{oid}/check-payment')
    async def check_payment(request:Request,oid:str):
        u=user(request);service.order(u['id'],oid)
        service.rate('payment-query:'+u['id'],10,60)
        result=await service.check_payment(oid,manual=True)
        return dict(result,order=service.order_view(service.order(u['id'],oid)))

    @app.post('/api/admin/orders/{oid}/check-payment')
    async def admin_check_payment(request:Request,oid:str):
        u=user(request,True);service.rate('payment-query:'+u['id'],10,60)
        result=await service.check_payment(oid,manual=True)
        return dict(result,order=service.order_view(service.db.one('SELECT * FROM orders WHERE id=?',(oid,))))

    @app.get('/api/campaign')
    async def campaign_info(request:Request):
        return service.campaign.public(request.state.user['id'] if request.state.user else None)
    @app.get('/invite/{code}')
    async def invite(request:Request,code:str):
        if len(code)>64:raise BusinessError('not_found',404)
        return await page(request,'invite.html',{'invite_code':code})
    @app.post('/api/invitations/bind')
    async def invitation_bind(request:Request):
        u=user(request);data=await body(request)
        service.rate('invitation:'+u['id'],15,60)
        service.campaign.bind(u['id'],data.get('code',''))
        return {'ok':True}
    @app.get('/campaign/rules')
    async def campaign_rules(request:Request):return await page(request,'campaign-rules.html')
    @app.get('/rewards')
    async def rewards_page(request:Request):
        u=user(request)
        return await page(request,'rewards.html',{'referral':service.campaign.profile(u['id'])})
    @app.post('/api/rewards/{rid}/claim')
    async def reward_claim(request:Request,rid:str):
        u=user(request);data=await body(request)
        await service.campaign.claim(u['id'],rid,data.get('target_id') or None)
        return {'ok':True}
    @app.get('/manage/campaign')
    async def campaign_admin(request:Request):
        user(request,True)
        return await page(request,'campaign-admin.html',{'report':service.campaign.admin()})
    @app.get('/api/campaign/admin')
    async def campaign_admin_data(request:Request):
        user(request,True);return service.campaign.admin()
    @app.post('/api/campaign/config')
    async def campaign_config(request:Request):
        return service.campaign.configure(user(request,True)['id'],await body(request))
    @app.post('/api/campaign/orders/{oid}/review')
    async def campaign_review(request:Request,oid:str):
        u=user(request,True);data=await body(request)
        service.campaign.review(u['id'],oid,data.get('state'),data.get('reason'))
        await service.campaign.reconcile()
        return {'ok':True}
    @app.post('/api/campaign/rewards/{rid}/retry')
    async def campaign_reward_retry(request:Request,rid:str):
        u=user(request,True);data=await body(request)
        service.campaign.retry(u['id'],rid,data.get('reason'));await service.campaign.reconcile();return {'ok':True}
    @app.post('/api/campaign/users/{uid}/classify')
    async def campaign_classify(request:Request,uid:str):
        u=user(request,True);data=await body(request)
        service.campaign.classify(u['id'],uid,data.get('excluded'),data.get('review_required'),data.get('reason'));return {'ok':True}
    @app.post('/api/campaign/reconcile')
    async def campaign_reconcile(request:Request):
        user(request,True);await service.campaign.reconcile();return {'ok':True}

    @app.get('/api/admin/{section}')
    async def admin_data(request:Request,section:str):
        user(request,True);return admin_context(section)
    @app.post('/api/admin/orders/{oid}/reconcile')
    async def reconcile_order(request:Request,oid:str):
        u=user(request,True);o=service.db.one('SELECT * FROM orders WHERE id=?',(oid,))
        if not o:raise BusinessError('not_found',404)
        if o['status']!='paid_pending':raise BusinessError('not_pending',409)
        with service.db.transaction() as c:c.execute('UPDATE orders SET next_attempt_at=0 WHERE id=?',(oid,))
        audit(u['id'],'reconcile.requested',oid,'operator retry of verified payment')
        service.audit('admin:'+u['id'],'admin.action','order',oid,op='reconcile.requested');await service.reconcile_pending()
        return {'order':service.order_view(service.db.one('SELECT * FROM orders WHERE id=?',(oid,)))}
    @app.post('/api/admin/products/{pid}/toggle')
    async def toggle_product(request:Request,pid:str):
        u=user(request,True);data=await body(request)
        if not isinstance(data.get('enabled'),bool):raise BusinessError('invalid_enabled')
        if pid not in {p['product_id'] for p in service.catalog()}:raise BusinessError('not_found',404)
        with service.db.transaction() as c:
            c.execute('UPDATE products SET enabled=? WHERE product_id=?',(int(data['enabled']),pid))
            service.db.audit(c,u['id'],'product.enabled',pid,str(data['enabled']),clock())
        service.audit('admin:'+u['id'],'admin.action','product',pid,op='product.enabled',enabled=data['enabled'])
        return {'product':next(p for p in service.catalog() if p['product_id']==pid)}
    def admin_context(section):
        if section=='orders':return {'orders':[service.order_view(o) for o in service.db.query('SELECT * FROM orders ORDER BY created_at DESC LIMIT 200')]}
        if section=='customers':return {'customers':service.db.query('SELECT id,email,is_admin,verified_at,created_at FROM users ORDER BY created_at DESC LIMIT 200'),'entitlements':service.db.query('SELECT * FROM entitlements ORDER BY updated_at DESC LIMIT 200')}
        if section=='products':return {'products':service.catalog()}
        if section=='grants':return {'grants':service.payment_attention()}
        if section=='migration':return {'migration_rows':service.db.query('SELECT * FROM migration_rows ORDER BY created_at LIMIT 200')}
        if section=='index':return {'metrics':dict(active_entitlements=service.db.one("SELECT COUNT(*) AS n FROM entitlements WHERE expires_at>? AND status='active'",(clock(),))['n'],pending_orders=service.db.one("SELECT COUNT(*) AS n FROM orders WHERE status='paid_pending'")['n'],migration_pending=service.db.one("SELECT COUNT(*) AS n FROM migration_rows WHERE state!='verified'")['n']),'orders':service.payment_attention(20)}
        raise BusinessError('not_found',404)
    async def with_health(uid):
        rows=service.entitlements(uid)
        for item in rows:
            if item['status']!='active':
                item['health']={'status':'expired','message':'授权已结束，保留期不延长访问权限。','checked_at':None}
                continue
            try:
                # Bounded control-plane read; never probes the upstream account.
                async with asyncio.timeout(3):
                    item['health']=await mirror.health(item['grant_id'])
            except (MirrorError,TimeoutError):
                item['health']={'status':'unknown','message':'暂时无法获取账号状态，请稍后查看。','checked_at':None}
        return rows

    async def page(request,name,extra=None,status_code=200):
        u=request.state.user
        ctx=dict(request=request,csrf_token=request.state.session['csrf'],user=safe_user(u),current_user=safe_user(u),page_title='ChatShare',active_nav=request.url.path,messages=[],community={'number':'1126584370','qr_url':'/static/community-qq.png'},products=service.catalog(),order=None,product=None,entitlement=None,orders=[],entitlements=[],errors={},form={},selected={'tier':'plus','pool_policy':'shared_5','duration_seconds':2592000},customers=[],grants=[],migration_rows=[],audit=[],metrics={},health=[{'feature':'镜像功能','status':'unknown','checked_at':None,'message':'此处尚无可靠的功能级健康观测；实际进入时由镜像校验。'}],now=clock(),request_key=secrets.token_urlsafe(24))
        if u and name!='error.html':
            ctx['entitlements']=await with_health(u['id']) if name in ('dashboard.html','status.html') else service.entitlements(u['id'])
            ctx['orders']=service.orders(u['id'])
            if name=='dashboard.html':ctx['current_services']=service.current_services(ctx['entitlements'])
            if name=='status.html':ctx['health']=[dict(e['health'],feature=e['tier'].capitalize()+' 账号') for e in ctx['entitlements']]
        ctx['campaign']=service.campaign.public(u['id'] if u else None)
        if name in ('home.html','plans.html','invite.html','checkout.html'):
            event='invite' if name=='invite.html' else ('checkout' if name=='checkout.html' else 'view')
            service.campaign.observe(request.state.session.get('token_hash',''),u['id'] if u else None,event)
            if ctx['campaign']['eligible']:service.campaign.observe(request.state.session.get('token_hash',''),u['id'],'eligible')
        ctx.update(faq=CONTENT['faq'],media=CONTENT['media'],announcements=CONTENT['announcements'])
        if extra:ctx.update(extra)
        ctx['purchase_services']=service.current_services([e for e in ctx['entitlements'] if e['status']=='active'])
        return templates.TemplateResponse(request=request,name=name,context=ctx,status_code=status_code)
    if cfg.fault_probe:
        @app.get('/__fault/500')
        async def fault_probe(request:Request):
            raise RuntimeError('logging_v2_fault_probe')
    @app.get('/')
    async def home(request:Request):return await page(request,'home.html')
    @app.get('/announcements')
    async def announcements_page(request:Request):return await page(request,'announcements.html')
    @app.get('/plans')
    async def plans_page(request:Request):
        catalog=service.catalog()
        # Four cheap local-control reads, never OpenAI health probes.
        groups={(p['tier'],p['pool_policy']) for p in catalog}
        async def getcap(pair):
            try:return pair,await mirror.capacity(*pair)
            except Exception:return pair,None
        caps=dict(await asyncio.gather(*(getcap(p) for p in groups)))
        for p in catalog:
            cap=caps[(p['tier'],p['pool_policy'])];p['capacity_unknown']=cap is None;p['available_seats']=cap.get('available_seats',0) if cap else None
        selected={'tier':request.query_params.get('tier','plus'),'pool_policy':request.query_params.get('pool_policy','shared_5'),'duration_seconds':2592000}
        if selected['tier'] not in ('plus','pro'):selected['tier']='plus'
        with contextlib.suppress(ValueError):selected['duration_seconds']=int(request.query_params.get('duration_seconds','2592000'))
        if selected['duration_seconds'] not in (86400,604800,2592000):selected['duration_seconds']=2592000
        return await page(request,'plans.html',{'products':catalog,'selected':selected})
    @app.get('/login')
    async def login_page(request:Request):return await page(request,'login.html')
    @app.get('/public-signin')
    async def public_signin(request:Request):
        state=request.query_params.get('state','')
        if not cfg.public_signin_origin or not re.fullmatch(r'[A-Za-z0-9_-]{43}',state):
            raise BusinessError('not_found',404)
        identity=user(request)
        at=service.clock()
        expiry=min(at+120,request.state.session['expires_at'])
        subject=identity['id']
        message=f'chatshare-public-signin:v1\n{cfg.public_signin_origin}\n{state}\n{subject}\n{expiry}'
        fields={'state':state,'subject':subject,'expires':expiry}
        if cfg.public_signin_quota:
            registered=service.db.one('SELECT created_at FROM users WHERE id=? AND banned_at IS NULL',(subject,))
            if not registered:raise BusinessError('login_required',401)
            fields['registered']=registered['created_at']
            message=message.replace('signin:v1','signin:v2',1)+'\n'+str(registered['created_at'])
        signature=hmac.new(cfg.public_signin_key.encode(),message.encode(),hashlib.sha256).hexdigest()
        return await page(request,'public_signin.html',{'public_signin_action':cfg.public_signin_origin+'/auth/callback',
             'public_signin_fields':dict(fields,signature=signature)})
    @app.get('/register')
    async def register_page(request:Request):return RedirectResponse('/login',302)
    @app.get('/recover')
    async def recover_page(request:Request):return await page(request,'recover.html')
    @app.get('/help')
    async def help_page(request:Request):return await page(request,'help.html')
    @app.get('/status')
    async def status_page(request:Request):return await page(request,'status.html')
    @app.get('/app')
    async def dashboard(request:Request):user(request);return await page(request,'dashboard.html')
    @app.get('/profile')
    async def profile_page(request:Request):user(request);return await page(request,'profile.html')
    @app.get('/checkout')
    async def checkout_page(request:Request):
        user(request);pid=request.query_params.get('product_id');p=next((p for p in service.catalog() if p['product_id']==pid and p['enabled']),None)
        if not p:raise BusinessError('product_unavailable',404)
        gid=request.query_params.get('renew_grant_id');ent=None
        if gid:
            ent=service.db.one('SELECT * FROM entitlements WHERE user_id=? AND grant_id=?',(request.state.user['id'],gid))
            if not ent:raise BusinessError('not_found',404)
            if ent['tier']!=p['tier'] or ent['pool_policy']!=p['pool_policy']:raise BusinessError('renewal_product_mismatch',409)
        promo=service.campaign.public(request.state.user['id'])
        if request.query_params.get('campaign')=='first' and (not promo['available'] or not promo['eligible'] or pid not in ('plus-shared_5-day','plus-shared_5-week') or gid):
            raise BusinessError('campaign_not_eligible',409)
        campaign_quote=promo if request.query_params.get('campaign')=='first' else None
        binding=service.db.one('SELECT inviter_id FROM campaign_bindings WHERE user_id=?',(request.state.user['id'],))
        invitation_summary='未绑定邀请，不影响首购赠时'
        if binding:
            used=service.db.one("SELECT COUNT(*) n FROM campaign_orders WHERE inviter_id=? AND state!='released'",(binding['inviter_id'],))['n']
            invitation_summary='已接受邀请；对方名额已满，本单不产生邀请奖励' if used>=5 else '已接受邀请；对方奖励不计入你的使用时长'
        renewal_state=await service.renewal_state(gid) if gid else None
        return await page(request,'checkout.html',{'product':p,'selected':p,'renew_grant_id':gid,'entitlement':ent,'renewal_state':renewal_state,'campaign_quote':campaign_quote,'invitation_summary':invitation_summary})
    @app.get('/pay')
    async def pay_page(request:Request):
        o=service.order(user(request)['id'],request.query_params.get('order_id',''));return await page(request,'pay.html',{'order':service.order_view(o)})
    @app.get('/renew')
    async def renew_page(request:Request):
        uid=user(request)['id'];eid=request.query_params.get('id') or request.query_params.get('entitlement_id');gid=request.query_params.get('grant_id')
        es=service.entitlements(uid);ent=next((e for e in es if e['id']==eid or e['grant_id']==gid),None)
        if not ent and len(es)==1:ent=es[0]
        if not ent:raise BusinessError('not_found',404)
        if ent['pool_policy'] not in SALE_POLICIES:raise BusinessError('product_unavailable',409)
        ps=[p for p in service.catalog() if p['tier']==ent['tier'] and p['pool_policy']==ent['pool_policy']]
        return await page(request,'renew.html',{'entitlement':ent,'products':ps,'renewal_state':await service.renewal_state(ent['grant_id'])})
    @app.get('/orders')
    async def orders_page(request:Request):user(request);return await page(request,'orders.html')
    @app.get('/orders/{oid}')
    async def order_page(request:Request,oid:str):return await page(request,'order.html',{'order':service.order_view(service.order(user(request)['id'],oid))})
    @app.get('/order')
    async def order_alias(request:Request):return RedirectResponse('/orders/'+request.query_params.get('id',''),303)
    @app.get('/admin')
    async def admin_page(request:Request):user(request,True);return RedirectResponse('/manage#commercial-business/orders',303)
    @app.get('/admin/orders/{oid}')
    async def admin_order_page(request:Request,oid:str):
        user(request,True);o=service.db.one('SELECT * FROM orders WHERE id=?',(oid,))
        if not o:raise BusinessError('not_found',404)
        from urllib.parse import quote
        return RedirectResponse('/manage?q='+quote(oid,safe='')+'#commercial-business/orders',303)
    @app.get('/admin/{section}')
    async def admin_section(request:Request,section:str):
        user(request,True);admin_context(section)
        destination='orders' if section in ('grants','index') else section
        return RedirectResponse('/manage#commercial-business/'+destination,303)
    from . import management, qa_bridge
    management.install(app, service, cfg, user, body, clock)
    from . import support_case
    support_case.install(app,user,body,audit)
    qa_bridge.install(app, cfg, user, clock)
    return app

PAGE_ERRORS={
    401:('请先登录','这个页面需要登录后查看。'),
    403:('没有权限访问','当前账号不能执行这个操作，或页面已失效。请刷新后重试。'),
    404:('页面不存在','链接可能已失效，或记录不存在、无权查看。'),
    405:('请求方式不正确','请返回上一页重新操作。'),
    409:('状态已变化','订单、库存或权益状态已经改变，请刷新后核对，不要重复付款。'),
    413:('内容太大','提交的内容超出限制。'),
    429:('操作太频繁','请稍等一会儿再试。'),
    500:('服务出错了','这次请求没有完成。已付款和订单记录不会因此丢失。'),
    502:('服务暂时不可用','后端服务没有响应，请稍后重试。'),
    503:('服务暂时不可用','正在维护或负载过高，请稍后重试。'),
    504:('服务响应超时','请稍后重试，不要重复付款。'),
}
ERRORS={'login_required':'请先登录。','forbidden':'没有访问权限。','invalid_login':'邮箱或登录信息不正确。','invalid_challenge':'验证码无效、过期或已使用。','rate_limited':'操作过于频繁，请稍后重试。','mail_unavailable':'邮件暂时无法发送，请稍后重试。','product_unavailable':'商品暂不可购买。','capacity_unavailable':'当前暂无可用席位。','pending_order_exists':'已有同档待处理订单，请先查看订单。','use_renewal':'已有有效服务，请从我的服务续费。','renewal_requires_review':'原账号当前无法确认可继续使用，暂不收款。请重新核对原席位。','renewal_original_account_occupied':'旧席位已释放，原账号当前已被占用，暂不收款。请重新核对原席位并选择同档位新席位。','grant_changed':'原权益状态已变化，请刷新续费页面后重试，暂不收款。','mirror_unavailable':'镜像服务暂不可用，请稍后重试。','entitlement_expired':'服务已到期，无法进入。','not_found':'记录不存在或无权访问。','csrf_rejected':'页面已失效，请刷新后重试。','origin_rejected':'请求来源不被允许。'}

ERRORS.update({
'campaign_quote_changed':'报价或活动配置已变化，请刷新页面重新确认。',
'campaign_not_eligible':'当前无法使用首购优惠，请查看常规套餐或联系管理员核验。',
'campaign_first_reserved':'已有首购订单待处理，请先查看订单。',
'campaign_unavailable':'活动当前不可购买，已承诺的权益继续处理。',
'campaign_coverage_missing':'可持续履约资源尚未确认，暂不能执行。',
'campaign_limit':'本期名额或赠送预算已用完。',
'campaign_cost_limit':'该套餐暂不满足活动成本要求。',
'invitation_invalid':'邀请链接无效、邀请人不符合条件或不能邀请自己。',
'invitation_already_bound':'已经接受其他邀请，不能改绑。',
'invitation_bind_before_order':'邀请关系需要在创建订单前确认。',
'campaign_reward_unavailable':'奖励尚不可领取，请查看当前状态。',
'campaign_reward_expired':'奖励领取期限已过，请联系管理员。',
'campaign_target_invalid':'请选择本人有效的Plus五人权益；其他套餐不可直接补时。',
'campaign_invalid_config':'配置不符合本期规则，请核对。',
'campaign_window_locked':'已有活动订单，不能修改活动起止时间。',
'campaign_review_invalid':'请核对操作条件，并填写具体对账依据。',
})
