"""Independent mirror control API and operator console."""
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


def build(db: Db, *, origin: str, mirror_origin: str, entry_key: str, account_limit: int = pb.DEFAULT_ACCOUNT_LIMIT, clients: dict | None = None, health_mirror_url: str = '') -> FastAPI:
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
        task = asyncio.create_task(sweep())
        from .health_worker import run as collect_health
        health_task=asyncio.create_task(collect_health(db,health_mirror_url,entry_key)) if health_mirror_url else None
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            if health_task:
                health_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):await health_task

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    app.mount('/static', StaticFiles(directory=str(Path(__file__).parent / 'static')), name='static')
    templates = Environment(loader=FileSystemLoader(Path(__file__).parent / 'templates'), autoescape=select_autoescape())

    @app.middleware('http')
    async def security(request, call_next):
        # Set by TraceMiddleware from the trusted inbound number; never re-minted here.
        request.state.request_id = request.scope.get('state', {}).get('request_id') or getattr(request.state, 'request_id', None) or ids.request_id()
        response = await call_next(request)
        response.headers.update({'Cache-Control': 'no-store', 'Referrer-Policy': 'same-origin',
            'X-Content-Type-Options': 'nosniff', 'X-Frame-Options': 'DENY',
            'X-Request-Id': request.state.request_id,
            'Content-Security-Policy': f"default-src 'self'; frame-ancestors 'none'; form-action 'self' {mirror_origin}; base-uri 'none'"})
        return response

    async def internal(request: Request):
        if not hmac.compare_digest(request.headers.get('x-mirror-internal-key', ''), entry_key):
            raise HTTPException(403)

    from .public_drain import Draining

    @app.exception_handler(Draining)
    async def draining(request, exc):
        return JSONResponse({'error': 'deployment_draining', 'detail': str(exc)}, status_code=503, headers={'Retry-After': '30'})

    @app.exception_handler(Denied)
    async def denied(request, exc):
        return JSONResponse({'error': str(exc), 'request_id': request.state.request_id}, status_code=403)

    @app.exception_handler(SoldOut)
    async def full(request, exc):
        return JSONResponse({'error': str(exc), 'request_id': request.state.request_id}, status_code=409)

    @app.get('/')
    async def home():
        return RedirectResponse('/admin', status_code=303)

    from . import public_admin, access_web
    public_admin.install(app, db, templates, origin)
    from . import management
    management.install(app, db, owner='commercial')
    access_web.install(app, db, origin, mirror_origin, clients)

    @app.post('/internal/entry/consume', dependencies=[Depends(internal)])
    async def consume(body: Ticket):
        grant = await db.run(lambda c: pb.consume_on(c, body.ticket, clock.now()))
        return vars(grant)

    @app.post('/internal/entry/validate', dependencies=[Depends(internal)])
    async def validate(body: Validation):
        valid = await db.read(lambda c: pb.validate_on(c, body.grant_id, body.account_id, body.seat, body.binding_id, clock.now()))
        return JSONResponse({'valid': valid}, status_code=200 if valid else 403)

    @app.post('/internal/entry/activity', dependencies=[Depends(internal)])
    async def activity(body: Activity):
        return await db.run(lambda c: pb.activity_on(c, body.grant_id, body.account_id,
            body.seat, body.binding_id, clock.now(), touch=body.touch))

    @app.post('/internal/tasks/start', dependencies=[Depends(internal)])
    async def start_task(body: Task):
        lease_id = await db.run(lambda c: pb.admit_task_on(c, body.grant_id, body.account_id,
            body.seat, body.binding_id, body.task_id, body.kind, clock.now(), account_limit=account_limit, continuation=body.continuation))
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
        row=await db.read(lambda c:c.execute('SELECT release_reason FROM pb_leases WHERE lease_id=?',(lease_id,)).fetchone())
        return {'interrupted': False, 'task': await db.read(lambda c: dict(r) if (r:=c.execute("SELECT t.conversation_id,t.message_id,t.tool_id,t.kind,'pb-'||l.owner_id AS seat,'b-'||l.owner_id AS binding_id FROM pb_tasks t JOIN pb_leases l USING(lease_id) WHERE t.lease_id=? AND t.task_id=?",(lease_id,task_id)).fetchone()) else {})}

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
    observability.install(app, lambda: db, SimpleNamespace(entry_key=entry_key, clients=clients or {}), business_jobs=False)
    return app


def application():
    import os
    import json
    from .environment import validate
    root=os.environ['MIRROR_CONTROL_STATE']
    origin=os.environ['MIRROR_CONTROL_ORIGIN']
    mirror_origin=os.environ['MIRROR_PUBLIC_ORIGIN']
    path=validate(root,origin,mirror_origin)
    clients=json.loads(os.environ.get('MIRROR_CLIENTS_JSON','{}'))
    return build(Db(path),origin=origin,mirror_origin=mirror_origin,
                 entry_key=os.environ['MIRROR_INTERNAL_KEY'],clients=clients,
                 health_mirror_url=os.environ.get('MIRROR_HEALTH_URL',''))
