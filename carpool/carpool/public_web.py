"""Isolated public-benefit application. No commerce routers or commercial cron.

Run with CARPOOL_DB pointing at the dedicated public database:
uvicorn carpool.public_web:application --factory --host 127.0.0.1 --port 8910
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import logging
import secrets
from datetime import UTC
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from pydantic import BaseModel, Field

from . import accounts, clock, ids, tracecontext
from . import public_benefit as pb
from . import public_borrow as borrow
from . import public_signin as signin
from .control_alloc import AllocUnavailable, ControlAlloc
from .db import Db
from .errors import Denied, SoldOut

log = logging.getLogger('carpool.public')


class Ticket(BaseModel):
    ticket: str = Field(min_length=1, max_length=120)


class Binding(BaseModel):
    account_id: str = Field(min_length=1, max_length=64)
    seat: str = Field(min_length=1, max_length=32)
    binding_id: str = Field(min_length=1, max_length=64)


class Validation(Binding):
    grant_id: str = Field(min_length=1, max_length=128)


class Activity(Validation):
    touch: bool = False


class Task(Validation):
    continuation: bool = False
    task_id: str = Field(min_length=1, max_length=128)
    kind: str


class Terminal(BaseModel):
    lease_id: str = Field(min_length=1, max_length=128)
    task_id: str = Field(min_length=1, max_length=128)
    state: str


class ExecutionSnapshot(BaseModel):
    boot_at: int = Field(ge=1)
    active: list[str] = Field(max_length=10000)


class RecoveryEvidence(BaseModel):
    task_id: str = Field(min_length=1, max_length=128)
    lease_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(max_length=40)
    progress_key: str = Field(default='', max_length=64)


class Claim(Binding):
    conv_id: str = Field(min_length=1, max_length=512)


class Titles(Binding):
    titles: dict[str, str] = Field(max_length=500)


class TaskReference(BaseModel):
    lease_id: str = Field(min_length=1, max_length=128)
    task_id: str = Field(min_length=1, max_length=128)
    conversation_id: str = Field(min_length=1, max_length=128)
    tool_id: str = Field(min_length=1, max_length=128)


class ChatReference(BaseModel):
    lease_id: str = Field(min_length=1, max_length=128)
    task_id: str = Field(min_length=1, max_length=128)
    conversation_id: str = Field(min_length=1, max_length=128)
    message_id: str = Field(min_length=1, max_length=128)


class Account(BaseModel):
    account_id: str = Field(min_length=1, max_length=64)


class BreakerSignal(BaseModel):
    account_id: str = Field(min_length=1, max_length=64)
    kind: str = Field(pattern='^(anonymous_document|core_401)$')
    seat: str = Field(default='', max_length=80)


class UploadReference(BaseModel):
    lease_id: str = Field(min_length=1, max_length=128)
    task_id: str = Field(min_length=1, max_length=128)
    file_ids: list[str] = Field(min_length=1, max_length=100)


def build(db: Db, *, origin: str, mirror_origin: str, entry_key: str, account_limit: int = pb.DEFAULT_ACCOUNT_LIMIT, queue_enabled: bool | None = None,
          commercial_origin: str = '', signin_key: str = '', signin_public_origin: str = '', quota_epoch: int = 0,
          alloc=None) -> FastAPI:
    from . import public_queue, public_queue_web
    from .config import settings as config
    # Legacy queue tooling remains for cancellation/audit, never new reservations.
    queue_enabled = False
    if not entry_key:
        raise ValueError('Public service requires an internal entry key')
    account_login = bool(commercial_origin or signin_key or signin_public_origin)
    from . import public_quota as quota
    if quota_epoch and not account_login:
        raise ValueError('Public quota requires account login')
    signin_audience = signin_public_origin or origin
    if account_login:
        signin.check_config(signin_audience,commercial_origin,signin_key)
    health_requested: set[str] = set()

    @contextlib.asynccontextmanager
    async def lifespan(app):
        db.migrate()
        from .public_slots import adopt_on
        db.write_now(lambda c:adopt_on(c,clock.now()))
        async def sweep():
            from .public_feedback import clear_contacts_on
            while True:
                await db.run(sweep_seats)
                await db.run(lambda c: clear_contacts_on(c, clock.now()))
                await asyncio.sleep(15)
        async def settle_returns():
            while True:
                try:
                    await borrow.reconcile_legacy(db, alloc)
                    await borrow.return_due(db, alloc)
                except Exception as exc:
                    log.error('shared return worker failed type=%s',type(exc).__name__)
                await asyncio.sleep(borrow.RETURN_INTERVAL)
        async def queue_loop():
            import logging
            while True:
                try:
                    await public_queue.tick(db, origin, entry_key, account_limit=account_limit)
                except Exception:
                    logging.getLogger(__name__).warning('public queue tick failed')
                await asyncio.sleep(15)
        async def health_loop():
            import logging

            from . import public_health
            while True:
                try:
                    await public_health.tick(db, health_requested)
                except Exception:
                    logging.getLogger(__name__).warning('public health tick failed')
                await asyncio.sleep(public_health.TICK_SECONDS)
        task = asyncio.create_task(sweep())
        return_task = asyncio.create_task(settle_returns()) if alloc is not None else None
        queue_task = asyncio.create_task(queue_loop()) if queue_enabled else None
        health_task = asyncio.create_task(health_loop()) if config.mirror_ready else None
        try:
            yield
        finally:
            for extra in (queue_task, health_task, return_task):
                if extra:
                    extra.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await extra
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    def sweep_seats(c):
        at=clock.now()
        quota.expire_borrowed_on(c,at)
        if account_login: signin.sweep_on(c,at)
        if quota_epoch and at>=quota_epoch: quota.sweep(c,at,quota_epoch)
        return pb.sweep_on(c,at)

    app.mount('/static', StaticFiles(directory=str(Path(__file__).parent / 'static')), name='static')
    templates = Environment(loader=FileSystemLoader(Path(__file__).parent / 'templates'), autoescape=select_autoescape())
    templates.globals['directory_css_version']=hashlib.sha256(
        Path(__file__).with_name('static').joinpath('public-directory.css').read_bytes()).hexdigest()[:10]
    # T6 (FB-B42A): show the date of each history entry in Beijing time.
    templates.filters['day'] = lambda at: clock.day_of(int(at)) if at else ''
    from datetime import datetime
    from zoneinfo import ZoneInfo
    templates.filters['quota_iso']=lambda at: datetime.fromtimestamp(at,UTC).isoformat()
    templates.filters['quota_time']=lambda at: datetime.fromtimestamp(at,ZoneInfo('America/New_York')).strftime('%m-%d %H:%M 美东')

    @app.middleware('http')
    async def security(request, call_next):
        # Set by TraceMiddleware from the trusted inbound number; never re-minted here.
        request.state.request_id = request.scope.get('state', {}).get('request_id') or getattr(request.state, 'request_id', None) or ids.request_id()
        response = await call_next(request)
        response.headers.update({'Cache-Control': 'no-store', 'Referrer-Policy': 'same-origin',
            'X-Content-Type-Options': 'nosniff', 'X-Frame-Options': 'DENY',
            'Content-Security-Policy': f"default-src 'self'; frame-ancestors 'none'; form-action 'self' {mirror_origin}; base-uri 'none'"})
        return response

    async def internal(request: Request):
        if not hmac.compare_digest(request.headers.get('x-carpool-key', ''), entry_key):
            raise HTTPException(403)

    async def same_origin(request: Request):
        if request.headers.get('origin') != origin:
            raise HTTPException(403)

    def message_request_id(request):
        # Logging v2: the notice on the home page reports the outcome of the
        # *previous* request (enter/resume/release), which redirected here. Show
        # that request's number so it finds the trace; fall back to this one.
        given = (request.query_params.get('rid') or '').lower()
        if not request.query_params.get('m'):
            return ''
        return given if tracecontext.REQUEST_ID.fullmatch(given) else request.state.request_id

    async def identity(request):
        if account_login:
            return await db.read(lambda c: signin.resolve_on(c,request.cookies.get(signin.COOKIE,''),clock.now()))
        return await db.read(lambda c: pb.resolve_visitor_on(c, request.cookies.get(pb.COOKIE, '')))

    @app.get('/auth/start')
    async def start_login():
        if not account_login: raise HTTPException(404)
        state=secrets.token_urlsafe(32)
        response=RedirectResponse(commercial_origin+'/public-signin?'+urlencode({'state':state}),303)
        response.set_cookie(signin.STATE_COOKIE,state,max_age=1200,secure=True,httponly=True,samesite='lax')
        return response

    @app.post('/auth/callback')
    async def login_callback(request: Request):
        if not account_login: raise HTTPException(404)
        if request.headers.get('origin') != commercial_origin: raise HTTPException(403)
        if request.headers.get('content-type','').split(';',1)[0] != 'application/x-www-form-urlencoded':
            raise HTTPException(400)
        from urllib.parse import parse_qs
        raw=bytearray()
        async for block in request.stream():
            if len(raw)+len(block)>2048: raise HTTPException(413)
            raw.extend(block)
        try:
            fields=parse_qs(raw.decode('ascii'),max_num_fields=5,strict_parsing=True)
        except (UnicodeError,ValueError):
            raise HTTPException(400) from None
        required={'state','subject','expires','signature'}
        if set(fields) not in (required,required|{'registered'}) or any(len(v)!=1 for v in fields.values()): raise HTTPException(400)
        at=clock.now()
        assertion=signin.check_assertion({k:v[0] for k,v in fields.items()},
                   request.cookies.get(signin.STATE_COOKIE,''),signin_audience,signin_key,at)
        if not assertion: raise HTTPException(403)
        session=await db.run(lambda c: signin.establish_on(c,*assertion,at))
        if not session: raise HTTPException(403)
        response=RedirectResponse('/#accounts',303)
        response.delete_cookie(signin.STATE_COOKIE,secure=True,httponly=True,samesite='lax')
        response.set_cookie(signin.COOKIE,session,max_age=signin.SESSION_SECONDS,secure=True,httponly=True,samesite='lax')
        response.delete_cookie(pb.COOKIE,secure=True,httponly=True,samesite='lax')
        return response

    @app.post('/auth/signout',dependencies=[Depends(same_origin)])
    async def signout(request: Request):
        if not account_login: raise HTTPException(404)
        def revoke(c):
            at=clock.now()
            visitor=signin.resolve_on(c,request.cookies.get(signin.COOKIE,''),at)
            if visitor:
                c.execute('DELETE FROM pb_signin_sessions WHERE visitor_hash=?',(pb._digest(visitor),))
                signin.sweep_on(c,at)
        await db.run(revoke)
        response=RedirectResponse('/',303)
        response.delete_cookie(signin.COOKIE,secure=True,httponly=True,samesite='lax')
        return response

    from .public_drain import Draining

    PAGE_ERRORS = {
        400: ('请求无效', '这个链接或请求格式不正确。'),
        401: ('需要登录', '这个页面需要登录后才能查看。'),
        403: ('无法完成这个操作', '页面已失效或没有权限，请回到首页刷新后重试。'),
        404: ('页面不存在', '链接可能已失效。'),
        405: ('请求方式不正确', '请回到首页重新操作。'),
        409: ('暂时没有空位', '当前没有可用席位，请稍后刷新。原有历史不会因此删除。'),
        413: ('内容太大', '提交的内容超出限制。'),
        429: ('访问太频繁', '请稍等一会儿再试。'),
        500: ('服务出错了', '这次请求没有完成，请稍后重试。'),
        502: ('服务暂时不可用', '请稍后重试。'),
        503: ('服务暂时不可用', '正在维护或负载过高，请稍后重试。'),
        504: ('服务响应超时', '请稍后重试。'),
    }

    def wants_html(request):
        if request.url.path.startswith(('/internal/', '/static/', '/capacity', '/identity', '/feedback/session')):
            return False
        accept = request.headers.get('accept', '')
        navigate = request.headers.get('sec-fetch-mode') == 'navigate'
        # Plain <form method=post> submissions (enter/resume/release) are navigations too.
        return navigate or 'text/html' in accept

    def error_response(request, status, code, detail='', headers=None):
        rid = getattr(request.state, 'request_id', '') or ''
        if not wants_html(request):
            body = {'error': code, 'request_id': rid}
            if detail:
                body['detail'] = detail
            return JSONResponse(body, status_code=status, headers=headers)
        title, message = PAGE_ERRORS.get(status, PAGE_ERRORS[500])
        html = templates.get_template('public_error.html').render(
            status=status, title=title, message=detail or message, request_id=rid)
        return HTMLResponse(html, status_code=status, headers=headers)

    @app.exception_handler(Draining)
    async def draining(request, exc):
        return error_response(request, 503, 'deployment_draining', str(exc), {'Retry-After': '30'})

    @app.exception_handler(Denied)
    async def denied(request, exc):
        return error_response(request, 403, str(exc), str(exc))

    @app.exception_handler(SoldOut)
    async def full(request, exc):
        return error_response(request, 409, str(exc))

    from starlette.exceptions import HTTPException as StarletteHTTPException

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        return error_response(request, exc.status_code, {404: 'not_found', 405: 'method_not_allowed'}.get(exc.status_code, 'http_error'),
                              headers=getattr(exc, 'headers', None))

    @app.middleware('http')
    async def unhandled(request, call_next):
        # Innermost of the user middlewares: an unexpected exception becomes a
        # page/JSON carrying the same request number the access line records.
        try:
            return await call_next(request)
        except Exception as exc:
            import logging
            logging.getLogger('carpool.public').error('unhandled_exception type=%s request_id=%s',
                                                       type(exc).__name__, getattr(request.state, 'request_id', ''))
            return error_response(request, 500, 'internal_error')

    @app.post('/identity', dependencies=[Depends(same_origin)])
    async def establish_identity(request: Request):
        # The browser serializes this operation across tabs using Web Locks.
        # GET pages must never set this cookie: a delayed first page could
        # otherwise overwrite an identity already being used by another tab.
        token = await identity(request)
        if account_login:
            return Response(status_code=204 if token else 401)
        response = Response(status_code=204)
        if token is None:
            from .public_identity import create_on
            source=request.client.host if request.client else 'unknown'
            try:
                token = await db.run(lambda c: create_on(c, source, entry_key, clock.now()))
            except SoldOut:
                return JSONResponse({'error':'identity_rate_limited','detail':'新访客请求较多，请稍后再试。'},status_code=429,headers={'Retry-After':'3600'})
            response.set_cookie(pb.COOKIE, token, secure=True, httponly=True,
                                samesite='lax', max_age=365*86400, path='/')
        return response

    @app.get('/')
    async def home(request: Request, history_page: Annotated[int, Query(ge=1)] = 1):
        token = await identity(request)
        from . import public_directory as directory
        # 控制面是合并号池的容量权威：目录展示哪些号、每档已用/共几席，
        # 都只能由它回答。它不可达时显示明确的「席位数据暂不可用」，
        # 绝不在这里另算一套本地数字。
        control = None
        directory_unavailable = False
        if alloc is not None:
            try:
                control = await alloc.directory()
            except AllocUnavailable as error:
                logging.getLogger('carpool.public').warning('directory unavailable: %s', error)
                directory_unavailable = True
        def directory_page(c):
            at = clock.now()
            enabled=bool(quota_epoch and at>=quota_epoch)
            if enabled:sweep_seats(c)
            if directory_unavailable:
                # Still expose the visitor's own leases so a held seat can be
                # released while the directory is down. Never show local
                # arithmetic as if it were the control view.
                hidden = [] if not token else [r[0] for r in c.execute(
                    'SELECT lease_id FROM pb_leases WHERE visitor_hash=? AND released_at IS NULL',
                    (pb._digest(token),))]
                return [], [], hidden, enabled, None, {}
            rows, hidden_leases, tiers = directory.list_on(c, token, at, control)
            previous = directory.transition_on(c, token, at, {row['number'] for row in rows})
            budgets=None
            if enabled and token:
                visitor=pb._digest(token)
                budgets=quota.snapshot(c,visitor,at,quota_epoch,recovery=True)
                held=c.execute("""SELECT l.account_id,q.deadline FROM pb_leases l LEFT JOIN pb_quota_leases q USING(lease_id)
                    WHERE l.visitor_hash=? AND l.released_at IS NULL""",(visitor,)).fetchone()
                local_accounts=directory.local_accounts_on(c)
                max_shared=(control or {}).get('lease_max_seconds')
                for row in rows:
                    item=budgets[row['tier']]
                    row['quota']=item
                    seconds=item['seconds']
                    if row['account_id'] not in local_accounts and type(max_shared) is int and max_shared>0:
                        seconds=min(seconds,max_shared)
                    row['minutes']=max(0,((held['deadline']-at) if row['lease_id'] and held and held['deadline'] else seconds)//60)
                    if not row['lease_id'] and (held or item['seconds']<quota.MINIMUM):
                        row['available']=False
                        row['state']='请先释放现有席位' if held else '个人额度不足'
            return rows, previous, hidden_leases, enabled, budgets, tiers
        rows, previous, hidden_leases, quota_live, budgets, tiers = await db.run(directory_page)
        messages = {'released': '席位已释放，历史仍保留。', 'not_held': '当前没有可释放的席位，请刷新列表。',
                    'full': '当前没有空余席位，请稍后刷新。',
                    'unavailable': '收藏的账号目前不在目录中，请查看下方账号。',
                    'choose': '请选择具体账号。原有历史快捷入口已停用，请记住账号名称，在账号内查看历史。'}
        response = HTMLResponse(templates.get_template('public.html').render(accounts=rows, previous=previous,
            hidden_leases=hidden_leases, account_login=account_login, signed_in=bool(token),
            quota_live=quota_live, budgets=budgets, tiers=tiers,
            directory_unavailable=directory_unavailable,
            commercial_home=commercial_origin,
            message=messages.get(request.query_params.get('m'), ''), request_id=message_request_id(request)))
        return response

    @app.get('/quota-rules')
    async def quota_rules(request: Request):
        at=clock.now()
        if not quota_epoch or at<quota_epoch:
            raise HTTPException(404)
        token=await identity(request)
        def details(c):
            visitor=pb._digest(token)
            profile=quota._profile(c,visitor)
            return quota.snapshot(c,visitor,at,quota_epoch), bool(profile and profile['first_entered_at'] is None)
        budgets,pending=await db.read(details) if token else (None,False)
        return HTMLResponse(templates.get_template('public_quota_rules.html').render(
            account_login=account_login,signed_in=bool(token),commercial_home=commercial_origin,
            budgets=budgets,quota_pending_new=pending))

    @app.get('/accounts/{number}')
    async def account_link(number: int):
        # Bookmarks locate an account; GET never occupies a seat. The link must
        # agree with the directory: when the control view is configured, a
        # borrowed account is reachable even though it is not in the local
        # eligible set, and a local account the control no longer lends is not.
        from . import public_directory as directory
        row = await db.read(lambda c: directory._account_on(c, number))
        visible = bool(row) and await db.read(lambda c: directory.visible_on(c, number, clock.now()))
        # face 行是本站自有虚拟行，不走控制面可见性判断
        # _account_on 在 faces-core 合并前返回 sqlite3.Row（无 .get），合并后返回 dict
        if row is not None and dict(row).get('is_face'):
            if not visible:
                return RedirectResponse('/?m=unavailable#accounts', status_code=303)
            return RedirectResponse('/#account-' + str(number), status_code=303)
        if row is not None and alloc is not None:
            try:
                control = await alloc.directory()
            except AllocUnavailable as error:
                logging.getLogger('carpool.public').warning('directory unavailable: %s', error)
                control = None
            if control is not None:
                # The display set is every serviceable account the control
                # lists (including full ones) plus this site's own locally
                # admitted accounts. A local account must pass the public
                # admission gate; a borrowed account is visible because the
                # control lists it.
                control_ids = {item.get('account_id')
                               for item in control.get('accounts') or []}
                local = await db.read(lambda c: directory.is_local_on(c, row['account_id']))
                if local:
                    # Local Free accounts are this site's own inventory; a
                    # local Plus/Pro account must be in the control view.
                    visible = bool(visible) and (row['tier'] == 'free'
                                                 or row['account_id'] in control_ids)
                else:
                    visible = row['account_id'] in control_ids
        if not visible:
            return RedirectResponse('/?m=unavailable#accounts', status_code=303)
        return RedirectResponse('/#account-' + str(number), status_code=303)

    @app.post('/enter/account/{number}', dependencies=[Depends(same_origin)])
    async def enter_account(request: Request, number: int):
        from . import public_directory as directory
        token = await identity(request)
        if not token:
            return RedirectResponse('/auth/start', 303) if wants_html(request) else error_response(request, 401, 'login_required')
        # 本地池里不可服务的号，是控制面按大类水位借出来的商业号。
        # 先保存归还意图，再向控制面借位。只有本地成功接管才撤销该意图。
        borrowed = None
        resume = None
        deadline = None
        pending_id = 'public-' + request.state.request_id
        if alloc is not None:
            target = await db.read(lambda c: directory._account_on(c, number))
            # face 行不走控制面借号路径：直接走本地 acquire_on
            if target is not None and dict(target).get('is_face'):
                def issue_face(c):
                    at = clock.now()
                    if account_login:
                        if signin.resolve_on(c, request.cookies.get(signin.COOKIE, ''), at) != token:
                            raise HTTPException(401)
                        sweep_seats(c)
                    enabled = bool(quota_epoch and at >= quota_epoch)
                    if enabled:
                        quota.ensure_entry(c, pb._digest(token), target['tier'], target['account_id'], at, quota_epoch)
                    lease = directory.acquire_on(c, token, number, at, account_limit)
                    if enabled:
                        quota.reserve_on(c, lease.lease_id, pb._digest(token), at)
                    ticket = pb.issue_on(c, token, lease.lease_id, at)
                    if account_login:
                        c.execute('INSERT INTO pb_signin_tickets VALUES (?,?)',
                                  (pb._digest(ticket), pb._digest(request.cookies[signin.COOKIE])))
                    return ticket
                try:
                    ticket = await db.run(issue_face)
                except SoldOut:
                    return RedirectResponse('/?' + urlencode({'m': 'full', 'rid': request.state.request_id}) + '#account-' + str(number), status_code=303)
                return RedirectResponse(f'{mirror_origin}/enter?t={ticket}', status_code=303)
            visible = await db.read(lambda c: directory.visible_on(c, number, clock.now())) if target else False
            local = False
            if target is not None:
                local = await db.read(lambda c: directory.is_local_on(c, target['account_id']))
            if target is not None and not visible and local:
                # A local account that failed the public gate (stale health,
                # unserviceable slot, breaker) must not be resurrected through
                # a direct POST by borrowing it from the control plane.
                return RedirectResponse('/?' + urlencode({'m':'unavailable','rid':request.state.request_id}) + '#accounts', status_code=303)
            if target is not None and not visible:
                def prepare(c):
                    at = clock.now()
                    if account_login and signin.resolve_on(c,request.cookies.get(signin.COOKIE,''),at)!=token:
                        raise HTTPException(401)
                    sweep_seats(c)
                    held = c.execute("""SELECT * FROM pb_leases WHERE visitor_hash=? AND account_id=?
                                      AND released_at IS NULL AND external=1""",
                                     (pb._digest(token),target['account_id'])).fetchone()
                    if held:
                        if not pb.external_live(held,at):
                            raise Denied('请先释放旧席位，再从目录重新进入。')
                        return held['lease_id'], None
                    from .public_drain import require_open_on
                    require_open_on(c)
                    if quota_epoch and at>=quota_epoch:
                        quota.ensure_entry(c,pb._digest(token),target['tier'],target['account_id'],at,quota_epoch)
                    deadline = at + borrow.RESERVE_WINDOW
                    if not c.execute("INSERT OR IGNORE INTO pb_borrow_returns VALUES (?,?)",
                                     (pending_id,deadline)).rowcount:
                        raise Denied('这次领席请求已处理，请刷新目录。')
                    return None, deadline
                resume, deadline = await db.run(prepare)
                if not resume:
                    try:
                        borrowed = await alloc.reserve(request.state.request_id,
                                                       preferred=target['account_id'],reserve_before=deadline)
                    except AllocUnavailable:
                        log.warning('shared reserve unconfirmed request_id=%s',request.state.request_id)
                    else:
                        if borrowed is None:
                            await db.run(lambda c:c.execute("DELETE FROM pb_borrow_returns WHERE lease_id=?",(pending_id,)))
                    if borrowed is None:
                        return RedirectResponse('/?' + urlencode({'m':'full','rid':request.state.request_id}) + '#account-' + str(number), status_code=303)
        def issue(c):
            at=clock.now()
            if account_login:
                if signin.resolve_on(c,request.cookies.get(signin.COOKIE,''),at)!=token:
                    raise HTTPException(401)
                sweep_seats(c)
            enabled=bool(quota_epoch and at>=quota_epoch)
            if enabled:
                target=directory._account_on(c,number)
                if target:
                    quota.ensure_entry(c,pb._digest(token),target['tier'],target['account_id'],at,quota_epoch)
            if resume:
                row = c.execute('SELECT * FROM pb_leases WHERE lease_id=? AND released_at IS NULL '
                                'AND visitor_hash=?',(resume,pb._digest(token))).fetchone()
                if not row or not pb.external_live(row,at):
                    raise SoldOut('席位已结束，请刷新目录。')
                lease_id = resume
            else:
                if borrowed and (deadline<=at or borrowed['expires_at']<=at or not c.execute(
                    "SELECT 1 FROM pb_borrow_returns WHERE lease_id=? AND due_at>?",
                    (pending_id,at)).fetchone()):
                    raise SoldOut('预留已过期，请刷新目录。')
                lease_id = directory.acquire_on(
                    c, token, number, at, account_limit,
                    external_tier=(borrowed or {}).get('tier', ''),
                    lease_id=(borrowed or {}).get('lease_id', '')).lease_id
                if borrowed and lease_id == pending_id:
                    if not c.execute('UPDATE pb_leases SET shared_expires_at=? WHERE lease_id=? AND external=1',
                                     (borrowed['expires_at'],lease_id)).rowcount:
                        raise Denied('共享席位状态已变化，请刷新目录。')
                    c.execute('DELETE FROM pb_borrow_returns WHERE lease_id=?',(pending_id,))
            if enabled:quota.reserve_on(c,lease_id,pb._digest(token),at)
            ticket=pb.issue_on(c, token, lease_id, at)
            if account_login:
                c.execute('INSERT INTO pb_signin_tickets VALUES (?,?)',
                          (pb._digest(ticket),pb._digest(request.cookies[signin.COOKIE])))
            return ticket
        try:
            ticket = await db.run(issue)
        except SoldOut:
            return RedirectResponse('/?' + urlencode({'m':'full','rid':request.state.request_id}) + '#account-' + str(number), status_code=303)
        return RedirectResponse(f'{mirror_origin}/enter?t={ticket}', status_code=303)

    @app.get('/healthz')
    async def healthz():
        return JSONResponse({'status': 'ok'})

    @app.get('/capacity')
    async def capacity():
        if alloc is not None:
            try:
                control = await alloc.directory()
            except AllocUnavailable:
                return JSONResponse({'error': 'capacity_unavailable'}, status_code=503)
            counts = {tier: {'total': 0, 'free': 0} for tier in ('free', 'plus', 'pro')}
            for item in control.get('categories', ()):
                tier = item['category'].partition(':')[0]
                if tier in counts:
                    counts[tier]['total'] += max(0, int(item['quota']))
                    counts[tier]['free'] += max(0, int(item['available']))
            return counts
        if quota_epoch and clock.now()>=quota_epoch:
            return await db.run(lambda c:(sweep_seats(c),pb.capacity_on(c))[1])
        return await db.read(pb.capacity_on)

    @app.post('/enter/{tier}', dependencies=[Depends(same_origin)])
    async def enter(request: Request, tier: str, fresh: bool = False):
        return RedirectResponse('/?' + urlencode({'m':'choose','rid':request.state.request_id}) + '#accounts', status_code=303)

    @app.post('/resume/{content_id}', dependencies=[Depends(same_origin)])
    async def resume_history(request: Request, content_id: str):
        return RedirectResponse('/?' + urlencode({'m':'choose','rid':request.state.request_id}) + '#accounts', status_code=303)

    @app.post('/release/{lease_id}', dependencies=[Depends(same_origin)])
    async def release(request: Request, lease_id: str):
        token = await identity(request)
        if not token:
            if account_login: raise HTTPException(401)
            raise Denied('匿名身份无效。')
        def release_owned(c):
            released = pb.release_on(c, token, lease_id, clock.now(), force=True)
            pending = released and c.execute('SELECT 1 FROM pb_borrow_returns WHERE lease_id=?',(lease_id,)).fetchone()
            return released, bool(pending)
        released, pending = await db.run(release_owned)
        if pending and alloc is not None:
            await borrow.return_one(db,alloc,lease_id)
        from urllib.parse import urlencode
        return RedirectResponse('/?' + urlencode({'m': 'released' if released else 'not_held', 'rid': request.state.request_id}), status_code=303)

    public_queue_web.install(app, db, templates, origin, mirror_origin, entry_key, same_origin, identity, queue_enabled)

    from . import public_admin
    public_admin.install(app, db, templates, origin)
    from . import management
    management.install(app, db, owner='public')
    from . import public_feedback
    public_feedback.install(app, db, templates, origin, identity)
    from . import shenlin_skin
    shenlin_skin.install(templates)

    @app.post('/internal/entry/consume', dependencies=[Depends(internal)])
    async def consume(body: Ticket):
        def take(c):
            at=clock.now()
            if account_login and not signin.allows_ticket_on(c,body.ticket,at): raise HTTPException(403)
            if quota_epoch and at>=quota_epoch:
                sweep_seats(c)
            grant=pb.consume_on(c,body.ticket,at)
            if quota_epoch and at>=quota_epoch:
                quota.start_on(c,body.ticket,at,quota_epoch)
            return grant
        grant = await db.run(take)
        return vars(grant)

    @app.post('/internal/entry/validate', dependencies=[Depends(internal)])
    async def validate(body: Validation):
        def check(c):
            at=clock.now()
            return ((not account_login or signin.allows_ticket_on(c,body.grant_id,at))
                    and (not quota_epoch or at<quota_epoch or quota.ticket_live(c,body.grant_id,at))
                    and pb.validate_on(c,body.grant_id,body.account_id,body.seat,body.binding_id,at))
        valid = await db.read(check)
        return JSONResponse({'valid': valid}, status_code=200 if valid else 403)

    @app.post('/internal/entry/activity', dependencies=[Depends(internal)])
    async def activity(body: Activity):
        def update(c):
            at=clock.now()
            if account_login and not signin.allows_ticket_on(c,body.grant_id,at): raise HTTPException(403)
            enabled=bool(quota_epoch and at>=quota_epoch)
            if enabled and not quota.ticket_live(c,body.grant_id,at):raise HTTPException(403)
            result=pb.activity_on(c, body.grant_id, body.account_id,body.seat, body.binding_id,at,touch=body.touch)
            if enabled:result['quota']=quota.activity(c,body.grant_id,at,quota_epoch)
            return result
        return await db.run(update)

    @app.post('/internal/entry/document', dependencies=[Depends(internal)])
    async def quota_document(body: Validation, success: bool):
        def record(c):
            at=clock.now()
            if not quota_epoch or at<quota_epoch:return False
            if not signin.allows_ticket_on(c,body.grant_id,at):raise HTTPException(403)
            if not pb.validate_on(c,body.grant_id,body.account_id,body.seat,body.binding_id,at):raise HTTPException(403)
            return quota.document_on(c,body.grant_id,success,at)
        return {'recorded':await db.run(record)}

    @app.post('/internal/tasks/start', dependencies=[Depends(internal)])
    async def start_task(body: Task):
        def admit(c):
            at=clock.now()
            if account_login and not signin.allows_ticket_on(c,body.grant_id,at): raise HTTPException(403)
            if quota_epoch and at>=quota_epoch:
                q=quota.ticket_live(c,body.grant_id,at)
                if not q:raise HTTPException(403)
                if q['deadline']-at<=quota.TAIL and not c.execute(
                    "SELECT 1 FROM pb_tasks WHERE task_id=? AND lease_id=? AND state='running'",
                    (body.task_id,q['lease_id'])).fetchone():
                    raise Denied('最后两分钟仅供已有任务收尾，请返回目录查看额度。')
            return pb.admit_task_on(c,body.grant_id,body.account_id,body.seat,body.binding_id,
                                    body.task_id,body.kind,at,account_limit=account_limit,continuation=body.continuation)
        lease_id = await db.run(admit)
        return {'lease_id': lease_id}

    @app.post('/internal/tasks/execution-snapshot', dependencies=[Depends(internal)])
    async def execution_snapshot(body: ExecutionSnapshot):
        from . import public_recovery
        return await db.run(lambda c: public_recovery.snapshot_on(c, body.boot_at, body.active, clock.now()))

    @app.post('/internal/tasks/recovery-evidence', dependencies=[Depends(internal)])
    async def recovery_evidence(body: RecoveryEvidence):
        from . import public_recovery
        return {'changed': await db.run(lambda c: public_recovery.observe_on(c, body.task_id, body.lease_id, body.reason, body.progress_key, clock.now()))}

    @app.post('/internal/tasks/finish', dependencies=[Depends(internal)])
    async def finish_task(body: Terminal):
        changed = await db.run(lambda c: pb.finish_task_on(c, body.lease_id, body.task_id, body.state, clock.now()))
        return {'changed': changed}

    @app.post('/internal/tasks/observe', dependencies=[Depends(internal)])
    async def observe_task(body: TaskReference):
        await db.run(lambda c: pb.observe_task_on(c, body.lease_id, body.task_id, body.conversation_id, body.tool_id))
        return {'ok': True}

    @app.post('/internal/tasks/observe-chat', dependencies=[Depends(internal)])
    async def observe_chat(body: ChatReference):
        await db.run(lambda c: pb.observe_chat_on(c, body.lease_id, body.task_id, body.conversation_id, body.message_id))
        return {'ok': True}

    @app.get('/internal/tasks/control', dependencies=[Depends(internal)])
    async def task_control(lease_id: str, task_id: str = ''):
        row=await db.read(lambda c:c.execute('SELECT * FROM pb_leases WHERE lease_id=?',(lease_id,)).fetchone())
        # Close the old local stream without sending a conversation-wide stop
        # that could affect a later user of the same shared account.
        if row and (row['release_reason'] == 'explicit' or not pb.external_live(row,clock.now())):
            return {'interrupted': True, 'task': {}}
        return {'interrupted': bool(row and row['release_reason'] in ('admin_maintenance','quota_expired','quota_concurrent','shared_expired')), 'task': await db.read(lambda c: dict(r) if (r:=c.execute("SELECT t.conversation_id,t.message_id,t.tool_id,t.kind,'pb-'||l.owner_id AS seat,'b-'||l.owner_id AS binding_id FROM pb_tasks t JOIN pb_leases l USING(lease_id) WHERE t.lease_id=? AND t.task_id=?",(lease_id,task_id)).fetchone()) else {})}

    @app.get('/internal/tasks/recovery-credentials', dependencies=[Depends(internal)])
    async def recovery_credentials(account_id: str, lease_id: str, task_id: str):
        payload = await db.read(lambda c: accounts.credentials_for_on(c, account_id,
            maintenance_task=(lease_id, task_id)))
        if payload is None:
            raise HTTPException(404)
        return payload

    @app.get('/internal/tasks/pending', dependencies=[Depends(internal)])
    async def pending_tasks(after_at: int = -1, after_id: str = '', mirror_boot: int = 0):
        if after_at < -1 or len(after_id) > 128:
            raise HTTPException(422)
        if mirror_boot:
            await db.run(lambda c: pb.recovery_seen_on(c, mirror_boot, clock.now()))
        rows = await db.read(lambda c: pb.pending_tasks_on(c, after=(after_at, after_id)))
        return {'tasks': rows, 'next': [rows[-1]['started_at'], rows[-1]['task_id']] if len(rows) == 100 else None}

    @app.post('/internal/tasks/observe-upload', dependencies=[Depends(internal)])
    async def observe_upload(body: UploadReference):
        await db.run(lambda c: pb.observe_upload_on(c, body.lease_id, body.task_id, body.file_ids))
        return {'ok': True}

    @app.post('/internal/account/credentials', dependencies=[Depends(internal)])
    async def credentials(body: Account):
        payload = None
        if alloc is not None:
            # 控制面是凭据权威，不只是因为借来的号本地没有：它还知道
            # **这个号是不是商业库存**，并把 `pool_policy` 一并给出。镜像用它
            # 决定要不要把账号历史共享给公益乘客——本地包没有这个字段，
            # 镜像会按 legacy 处理，那等于把商业乘客的对话开放给免费用户。
            try:
                payload = await alloc.credentials(body.account_id)
            except AllocUnavailable as error:
                logging.getLogger('carpool.public').warning(
                    'credential authority unreachable for %s (%s); using local',
                    body.account_id, error)
        if payload is None:
            payload = await db.read(lambda c: accounts.credentials_for_on(c, body.account_id))
            if payload is not None:
                # 本地只答 active 的号，而商业号在本地一律 paused/off——
                # 所以走到这里的一定是公益号，历史共享是它的产品承诺（legacy）。
                payload = {**payload, 'pool_policy': 'legacy'}
        if payload is None:
            raise HTTPException(404)
        return payload

    @app.post('/internal/breaker/signal', dependencies=[Depends(internal)])
    async def breaker_signal(body: BreakerSignal):
        from . import public_breaker
        state = await db.run(lambda c: public_breaker.signal_on(c, body.account_id, body.kind, body.seat, clock.now()))
        if state:
            health_requested.add(body.account_id)
        return {'state': state, 'mode': public_breaker.mode()}

    @app.get('/internal/breaker/state', dependencies=[Depends(internal)])
    async def breaker_state(account_id: str):
        from . import public_breaker
        def read(c):
            row = c.execute('SELECT state,shadow FROM pb_account_breaker WHERE account_id=?', (account_id,)).fetchone()
            unhealthy = c.execute('SELECT 1 FROM account_health WHERE account_id=? AND state IN (?,?)',
                                  (account_id, *public_breaker.UNHEALTHY)).fetchone() is not None
            return {'state': row['state'] if row else '', 'shadow': bool(row['shadow']) if row else False,
                    'unhealthy': unhealthy, 'mode': public_breaker.mode()}
        return await db.read(read)

    @app.get('/internal/conversations', dependencies=[Depends(internal)])
    async def snapshot(account_id: str):
        return await db.read(lambda c: pb.snapshot_on(c, account_id))

    @app.post('/internal/conversations/claim', dependencies=[Depends(internal)])
    async def claim(body: Claim):
        ok = await db.run(lambda c: pb.claim_on(c, body.account_id, body.seat, body.conv_id, body.binding_id, clock.now()))
        return JSONResponse({'claimed': ok}, status_code=200 if ok else 409)

    @app.post('/internal/conversations/titles', dependencies=[Depends(internal)])
    async def titles(body: Titles):
        # Acknowledge old durable outbox entries without continuing the retired index.
        return {'updated': 0}

    @app.get('/internal/usage', dependencies=[Depends(internal)])
    async def usage():
        return {'counters': []}

    @app.post('/internal/usage', dependencies=[Depends(internal)])
    async def record_usage():
        return {'ok': True}

    from types import SimpleNamespace

    from . import observability
    observability.install(app, lambda: db, SimpleNamespace(entry_key=entry_key), business_jobs=False)
    import os
    if os.environ.get("CARPOOL_CONTROL_ALLOC"):
        log.warning(
            "CARPOOL_CONTROL_ALLOC 仍然设置，但公益站已改用 account_serving_sites 分配，该变量不再生效。"
        )
    return app


def application():
    import os

    from .config import settings
    from .public_environment import validate
    path = validate(os.environ.get('CARPOOL_PUBLIC_STATE_DIR'), settings.db_path,
                    settings.public_origin, settings.mirror_origin)
    return build(Db(path), origin=settings.public_origin,
                 mirror_origin=settings.mirror_origin, entry_key=settings.entry_key,
                 commercial_origin=os.environ.get('CARPOOL_COMMERCIAL_SIGNIN_ORIGIN',''),
                 signin_key=os.environ.get('CARPOOL_COMMERCIAL_SIGNIN_KEY',''),
                 signin_public_origin=os.environ.get('CARPOOL_SIGNIN_PUBLIC_ORIGIN',''),
                 quota_epoch=int(os.environ.get('CARPOOL_PUBLIC_QUOTA_EPOCH','0')),
                 alloc=ControlAlloc(settings.control_origin, settings.control_key)
                 if settings.alloc_ready else None)
