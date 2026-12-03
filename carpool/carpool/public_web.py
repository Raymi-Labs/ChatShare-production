"""Isolated public-benefit application. No commerce routers or commercial cron.

Run with CARPOOL_DB pointing at the dedicated public database:
uvicorn carpool.public_web:application --factory --host 127.0.0.1 --port 8910
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
from pathlib import Path
from jinja2 import Environment, FileSystemLoader, select_autoescape
from fastapi.staticfiles import StaticFiles

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from . import accounts, admins, clock, ids, public_benefit as pb
from .db import Db
from .errors import Denied, SoldOut


class Ticket(BaseModel):
    ticket: str = Field(min_length=1, max_length=120)


class Binding(BaseModel):
    account_id: str = Field(min_length=1, max_length=64)
    seat: str = Field(min_length=1, max_length=32)
    binding_id: str = Field(min_length=1, max_length=64)


class Validation(Binding):
    grant_id: str = Field(min_length=1, max_length=128)


class Task(Validation):
    task_id: str = Field(min_length=1, max_length=128)
    kind: str


class Terminal(BaseModel):
    lease_id: str = Field(min_length=1, max_length=128)
    task_id: str = Field(min_length=1, max_length=128)
    state: str


class Claim(Binding):
    conv_id: str = Field(min_length=1, max_length=512)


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


class UploadReference(BaseModel):
    lease_id: str = Field(min_length=1, max_length=128)
    task_id: str = Field(min_length=1, max_length=128)
    file_ids: list[str] = Field(min_length=1, max_length=100)


def build(db: Db, *, origin: str, mirror_origin: str, entry_key: str, account_limit: int = pb.DEFAULT_ACCOUNT_LIMIT, queue_enabled: bool | None = None) -> FastAPI:
    from .config import settings as config
    from . import public_queue, public_queue_web
    queue_enabled = config.mail_ready if queue_enabled is None else queue_enabled
    if not entry_key:
        raise ValueError('Public service requires an internal entry key')

    @contextlib.asynccontextmanager
    async def lifespan(app):
        db.migrate()
        from .public_slots import adopt_on
        db.write_now(lambda c:adopt_on(c,clock.now()))
        async def sweep():
            while True:
                await db.run(lambda c: pb.sweep_on(c, clock.now()))
                await asyncio.sleep(15)
        async def queue_loop():
            import logging
            while True:
                try:
                    await public_queue.tick(db, origin, entry_key, account_limit=account_limit)
                except Exception:
                    logging.getLogger(__name__).warning('public queue tick failed')
                await asyncio.sleep(15)
        task = asyncio.create_task(sweep())
        queue_task = asyncio.create_task(queue_loop()) if queue_enabled else None
        try:
            yield
        finally:
            if queue_task:
                queue_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await queue_task
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    app.mount('/static', StaticFiles(directory=str(Path(__file__).parent / 'static')), name='static')
    templates = Environment(loader=FileSystemLoader(Path(__file__).parent / 'templates'), autoescape=select_autoescape())

    @app.middleware('http')
    async def security(request, call_next):
        request.state.request_id = getattr(request.state, 'request_id', None) or ids.request_id()
        response = await call_next(request)
        response.headers.update({'Cache-Control': 'no-store', 'Referrer-Policy': 'same-origin',
            'X-Content-Type-Options': 'nosniff', 'X-Frame-Options': 'DENY',
            'X-Request-Id': request.state.request_id,
            'Content-Security-Policy': f"default-src 'self'; frame-ancestors 'none'; form-action 'self' {mirror_origin}; base-uri 'none'"})
        return response

    async def internal(request: Request):
        if not hmac.compare_digest(request.headers.get('x-carpool-key', ''), entry_key):
            raise HTTPException(403)

    async def same_origin(request: Request):
        if request.headers.get('origin') != origin:
            raise HTTPException(403)

    async def identity(request):
        return await db.read(lambda c: pb.resolve_visitor_on(c, request.cookies.get(pb.COOKIE, '')))

    @app.exception_handler(Denied)
    async def denied(request, exc):
        return JSONResponse({'error': str(exc), 'request_id': request.state.request_id}, status_code=403)

    @app.exception_handler(SoldOut)
    async def full(request, exc):
        return JSONResponse({'error': str(exc), 'request_id': request.state.request_id}, status_code=409)

    @app.post('/identity', dependencies=[Depends(same_origin)])
    async def establish_identity(request: Request):
        # The browser serializes this operation across tabs using Web Locks.
        # GET pages must never set this cookie: a delayed first page could
        # otherwise overwrite an identity already being used by another tab.
        token = await identity(request)
        response = Response(status_code=204)
        if token is None:
            token = await db.run(lambda c: pb.create_visitor_on(c, clock.now()))
            response.set_cookie(pb.COOKIE, token, secure=True, httponly=True,
                                samesite='lax', max_age=365*86400, path='/')
        return response

    @app.get('/')
    async def home(request: Request):
        token = await identity(request)
        capacity = await db.read(pb.capacity_on)
        held = await db.read(lambda c: {r[0]:r[1] for r in c.execute(
            'SELECT tier,lease_id FROM pb_leases WHERE visitor_hash=? AND released_at IS NULL', (pb._digest(token),))}) if token else {}
        messages = {'released': '席位已释放，历史仍保留。', 'running': '仍有任务进行中，暂不释放席位。',
                    'full': '当前没有空余席位，请稍后刷新。',
                    'original-full': '原会话所在账号暂时不可用，请稍后刷新。也可另开新对话，原对话不会迁移。'}
        fresh_tier = request.query_params.get('tier') if request.query_params.get('m') == 'original-full' else None
        if fresh_tier not in ('free', 'plus', 'pro'):
            fresh_tier = None
        resume = request.query_params.get('resume', '')
        target = await db.read(lambda c: pb.resume_target_on(c, token, resume))
        response = HTMLResponse(templates.get_template('public.html').render(capacity=capacity, held=held,
            resume=resume if target else '',
            message=messages.get(request.query_params.get('m'), ''), request_id='', fresh_tier=fresh_tier, queue_enabled=queue_enabled))
        return response

    @app.get('/capacity')
    async def capacity():
        return await db.read(pb.capacity_on)

    @app.post('/enter/{tier}', dependencies=[Depends(same_origin)])
    async def enter(request: Request, tier: str, fresh: bool = False):
        token = await identity(request)
        if not token:
            raise Denied('请刷新首页后进入。')
        original_account = ''
        def issue(c):
            nonlocal original_account
            if not fresh:
                previous = c.execute(
                    'SELECT account_id FROM pb_leases WHERE visitor_hash=? AND tier=? '
                    'ORDER BY rowid DESC LIMIT 1', (pb._digest(token), tier)).fetchone()
                original_account = previous['account_id'] if previous else ''
            lease = pb.acquire_on(c, token, tier, clock.now(), account_id=original_account, queue_enabled=queue_enabled, account_limit=account_limit)
            return pb.issue_on(c, token, lease.lease_id, clock.now())
        try:
            ticket = await db.run(issue)
        except SoldOut:
            target = f'/?m=original-full&tier={tier}' if original_account else '/?m=full'
            return RedirectResponse(target, status_code=303)
        return RedirectResponse(f'{mirror_origin}/enter?t={ticket}', status_code=303)

    @app.post('/resume/{content_id}', dependencies=[Depends(same_origin)])
    async def resume_history(request: Request, content_id: str):
        token = await identity(request)
        def issue(c):
            lease = pb.resume_on(c, token, content_id, clock.now(), queue_enabled=queue_enabled, account_limit=account_limit)
            return pb.issue_on(c, token, lease.lease_id, clock.now())
        try:
            ticket = await db.run(issue)
        except SoldOut:
            from urllib.parse import urlencode
            return RedirectResponse('/?' + urlencode({'m':'original-full', 'resume':content_id}), status_code=303)
        from urllib.parse import urlencode
        return RedirectResponse(mirror_origin + '/enter?' + urlencode({'t':ticket, 'next':'/c/'+content_id}), status_code=303)

    @app.post('/release/{lease_id}', dependencies=[Depends(same_origin)])
    async def release(request: Request, lease_id: str):
        token = await identity(request)
        if not token:
            raise Denied('匿名身份无效。')
        released = await db.run(lambda c: pb.release_on(c, token, lease_id, clock.now()))
        return RedirectResponse('/?m=' + ('released' if released else 'running'), status_code=303)

    public_queue_web.install(app, db, templates, origin, mirror_origin, entry_key, same_origin, identity, queue_enabled)

    from . import public_admin
    public_admin.install(app, db, templates, origin)

    @app.post('/internal/entry/consume', dependencies=[Depends(internal)])
    async def consume(body: Ticket):
        grant = await db.run(lambda c: pb.consume_on(c, body.ticket, clock.now()))
        return vars(grant)

    @app.post('/internal/entry/validate', dependencies=[Depends(internal)])
    async def validate(body: Validation):
        valid = await db.read(lambda c: pb.validate_on(c, body.grant_id, body.account_id, body.seat, body.binding_id, clock.now()))
        return JSONResponse({'valid': valid}, status_code=200 if valid else 403)

    @app.post('/internal/tasks/start', dependencies=[Depends(internal)])
    async def start_task(body: Task):
        lease_id = await db.run(lambda c: pb.admit_task_on(c, body.grant_id, body.account_id,
            body.seat, body.binding_id, body.task_id, body.kind, clock.now(), account_limit=account_limit))
        return {'lease_id': lease_id}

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
        row=await db.read(lambda c:c.execute('SELECT release_reason FROM pb_leases WHERE lease_id=?',(lease_id,)).fetchone())
        return {'interrupted': bool(row and row[0]=='admin_maintenance'), 'task': await db.read(lambda c: dict(r) if (r:=c.execute("SELECT t.conversation_id,t.message_id,t.tool_id,t.kind,'pb-'||l.owner_id AS seat,'b-'||l.owner_id AS binding_id FROM pb_tasks t JOIN pb_leases l USING(lease_id) WHERE t.lease_id=? AND t.task_id=?",(lease_id,task_id)).fetchone()) else {})}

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
        payload = await db.read(lambda c: accounts.credentials_for_on(c, body.account_id))
        if payload is None:
            raise HTTPException(404)
        return payload

    @app.get('/internal/conversations', dependencies=[Depends(internal)])
    async def snapshot(account_id: str):
        return await db.read(lambda c: pb.snapshot_on(c, account_id))

    @app.post('/internal/conversations/claim', dependencies=[Depends(internal)])
    async def claim(body: Claim):
        ok = await db.run(lambda c: pb.claim_on(c, body.account_id, body.seat, body.conv_id, body.binding_id, clock.now()))
        return JSONResponse({'claimed': ok}, status_code=200 if ok else 409)

    @app.post('/internal/conversations/titles', dependencies=[Depends(internal)])
    async def titles():
        # Public identity persistence needs ownership, not private chat titles.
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
    return app


def application():
    import os
    from .config import settings
    from .public_environment import validate
    path = validate(os.environ.get('CARPOOL_PUBLIC_STATE_DIR'), settings.db_path,
                    settings.public_origin, settings.mirror_origin)
    return build(Db(path), origin=settings.public_origin,
                 mirror_origin=settings.mirror_origin, entry_key=settings.entry_key)
