"""Independent mirror control API and operator console."""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from pydantic import BaseModel, Field

from . import accounts, clock, ids, runtime
from . import public_benefit as pb
from .db import Db
from .errors import Denied, SoldOut

log = logging.getLogger("mirror_control")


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


class SupportBinding(BaseModel):
    account_id: str = Field(pattern=r'^[A-Za-z0-9_-]{1,64}$')
    seat: str = Field(pattern=r'^pb-[1-9][0-9]{0,17}$')
    conversation: str = Field(pattern=r'^[A-Za-z0-9_-]{1,128}$')
    instance_id: str = Field(pattern=r'^[A-Za-z0-9._:-]{1,64}$')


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
    # 可选。镜像带上自己的实例 id 之后，控制面才知道"这次取凭据的人是不是
    # 这个号现在的 owner"。不带 = 兼容期的旧调用，行为与以前完全一致。
    instance_id: str = Field(default='', max_length=64)


class RuntimeClaim(BaseModel):
    account_id: str = Field(min_length=1, max_length=64)
    instance_id: str = Field(min_length=1, max_length=64,
                             pattern=r'^[A-Za-z0-9._:-]+$')
    # 租约秒数。默认 120：够扛一次 GC/网络抖动，又短到崩溃后两分钟内能被接管。
    ttl: int = Field(default=120, ge=runtime.MIN_TTL, le=runtime.MAX_TTL)


class RuntimeRelease(BaseModel):
    account_id: str = Field(min_length=1, max_length=64)
    instance_id: str = Field(min_length=1, max_length=64,
                             pattern=r'^[A-Za-z0-9._:-]+$')


class UploadReference(BaseModel):
    lease_id: str = Field(min_length=1, max_length=128)
    task_id: str = Field(min_length=1, max_length=128)
    file_ids: list[str] = Field(min_length=1, max_length=100)


class AllocRequest(BaseModel):
    site: str = Field(pattern='^(public|commercial)$')
    request_id: str = Field(min_length=1, max_length=128)
    qualified: bool = True
    # 公益目录里用户点的是具体账号；偏好不能越过大类水位。
    preferred: str = Field(default='', max_length=64)
    # 可选。带了这个 id，分配器就不会把"另一个未过期实例正在写"的号发出去。
    # 不带 = 兼容期，候选集与以前一样。
    instance_id: str = Field(default='', max_length=64)
    # A caller that persisted an in-flight return can reclaim an ambiguous
    # reserve after this bound. Never create a late lease after that point.
    reserve_before: int | None = Field(default=None, gt=0)


class AllocRelease(BaseModel):
    site: str = Field(pattern='^(public|commercial)$')
    lease_id: str = Field(min_length=1, max_length=128)
    # 可选。带了就要求调用方是那个号当前的 owner。
    instance_id: str = Field(default='', max_length=64)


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
        health_task=asyncio.create_task(collect_health(db,health_mirror_url,entry_key,lock=probe_lock)) if health_mirror_url else None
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
    probe_lock = asyncio.Lock()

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

    from . import access_web, public_admin
    public_admin.install(app, db, templates, origin)
    from . import management
    async def probe_one(account_id, actor):
        import httpx

        from .health_worker import manual_probe
        if probe_lock.locked():
            raise HTTPException(409, 'probe_busy')
        async with probe_lock, httpx.AsyncClient(base_url=health_mirror_url, timeout=40,
                                     follow_redirects=False, trust_env=False) as client:
            return await manual_probe(db, client, entry_key, account_id, actor)
    management.install(app, db, owner='commercial', probe_one=probe_one if health_mirror_url else None)
    access_web.install(app, db, origin, mirror_origin, clients)

    @app.post('/internal/entry/consume', dependencies=[Depends(internal)])
    async def consume(body: Ticket):
        grant = await db.run(lambda c: pb.consume_on(c, body.ticket, clock.now()))
        return vars(grant)

    @app.post('/internal/entry/validate', dependencies=[Depends(internal)])
    async def validate(body: Validation):
        valid = await db.read(lambda c: pb.validate_on(c, body.grant_id, body.account_id, body.seat, body.binding_id, clock.now()))
        return JSONResponse({'valid': valid}, status_code=200 if valid else 403)

    @app.post('/internal/support-download/binding', dependencies=[Depends(internal)])
    async def support_download_binding(body: SupportBinding):
        from .support_download import binding_on
        result = await db.read(lambda c: binding_on(c, body.account_id, body.seat,
            body.conversation, body.instance_id, clock.now()))
        if result is None:
            raise HTTPException(403, 'support_target_denied')
        return result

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
        await db.read(lambda c:c.execute('SELECT release_reason FROM pb_leases WHERE lease_id=?',(lease_id,)).fetchone())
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

    # ---- 运行态归属（P0.3）---------------------------------------------
    #
    # 三个端点合成一件事：这个号现在归谁。claim 是写（认领/续期），release
    # 是写（只有 owner 能撤），查询只走库。TTL 到期即空闲，所以实例崩溃后
    # 不需要任何人替它释放。

    @app.post('/internal/runtime/claim', dependencies=[Depends(internal)])
    async def runtime_claim(body: RuntimeClaim):
        result = await db.run(lambda c: runtime.claim_on(
            c, body.account_id, body.instance_id, body.ttl, clock.now()))
        if not result['claimed']:
            # 只回到期时间。持有者身份是排查信息，不是鉴权信息——不从这里出去。
            return JSONResponse(
                {'error': 'account_in_use',
                 'detail': 'another instance holds this account',
                 'lease_until': result['lease_until']},
                status_code=409)
        return {'claimed': True, 'lease_until': result['lease_until']}

    @app.post('/internal/runtime/release', dependencies=[Depends(internal)])
    async def runtime_release(body: RuntimeRelease):
        result = await db.run(lambda c: runtime.release_on(
            c, body.account_id, body.instance_id, clock.now()))
        if result.get('lease_until') is not None and not result.get('released'):
            return JSONResponse(
                {'error': 'not_owner',
                 'detail': 'another instance holds this account',
                 'lease_until': result['lease_until']},
                status_code=409)
        return {'released': bool(result.get('released'))}

    @app.post('/internal/account/credentials', dependencies=[Depends(internal)])
    async def credentials(body: Account):
        if not body.instance_id:
            # 兼容期：还没升级的镜像不带实例 id。行为完全不变，但日志里标出来，
            # 这样"护栏还没覆盖到哪个调用方"是能查的，而不是靠猜。
            log.info('legacy credential caller without instance_id account=%s',
                     body.account_id)
            payload = await db.read(lambda c: accounts.credentials_for_on(c, body.account_id))
        else:
            def serve(c):
                conflict = runtime.conflict_on(c, body.account_id,
                                               body.instance_id, clock.now())
                if conflict is not None:
                    return conflict, None
                return None, accounts.credentials_for_on(c, body.account_id)

            conflict, payload = await db.read(serve)
            if conflict is not None:
                # 非 owner 拿不到任何凭据字段；只告诉它"另有一个实例在服务"，
                # 以及那个租约什么时候到期（好让它到点重试）。
                return JSONResponse(
                    {'error': 'account_in_use',
                     'detail': 'another instance is serving this account',
                     'lease_until': conflict.lease_until},
                    status_code=409)
        if payload is None:
            raise HTTPException(404)
        return payload

    # ---- 跨站分配器（账本合并 · M1）------------------------------------
    #
    # 公益站用这三个端点换取席位，而不是自己读 `pb_leases` 挑号。这样"一个池子"
    # 才成立：控制面同时看得见商业租约和公益租约，预留水位才有意义。
    #
    # 目前只接受 `site='public'`。商业侧仍走 `commerce._choose_on`——把一条正在
    # 卖钱的路径改成远程调用，收益只是"代码更整齐"，风险却是整条付费链路，
    # 所以那一步等公益侧跑稳之后再谈。

    from . import allocator, pool_store, public_pool_policy

    @app.post('/internal/alloc/reserve', dependencies=[Depends(internal)])
    async def alloc_reserve(body: AllocRequest):
        def reserve(c):
            now = clock.now()
            if body.reserve_before is not None and not now < body.reserve_before <= now + 60:
                return allocator.Refused(reason='sold_out', detail='reservation window closed')
            prior = c.execute(
                """SELECT l.*, a.tier FROM pool_leases l JOIN accounts a USING(account_id)
                   WHERE l.site=? AND l.request_id=?""", (body.site, body.request_id)).fetchone()
            # 带了 instance_id 才是护栏生效的调用。没带的是兼容期调用，
            # 候选集与改动前完全一致。
            if body.instance_id:
                target = prior['account_id'] if prior else body.preferred
                if target:
                    conflict = runtime.conflict_on(c, target,
                                                   body.instance_id, now)
                    if conflict is not None:
                        return conflict
                store = runtime.OwnerFilteredStore(
                    pool_store.SqliteStore(c),
                    runtime.blocked_accounts_on(c, body.instance_id, now))
            else:
                store = pool_store.SqliteStore(c)
            if prior is not None:
                if (not body.qualified or (body.preferred and prior['account_id'] != body.preferred)
                        or prior['released_at'] is not None or prior['expires_at'] <= now):
                    return allocator.Refused(reason='sold_out', detail='reservation no longer available')
                return {key: prior[key] for key in ('lease_id','account_id','seat','site','tier','expires_at')}
            if body.preferred and body.site == 'public':
                from . import serviceability
                if serviceability.serviceable_on(c, body.preferred) is None:
                    return allocator.Refused(reason='sold_out',
                                             detail='preferred account cannot serve right now')
            result = allocator.Allocator(store, reserve=public_pool_policy.reserve_on(c)).reserve(
                body.site, body.request_id, qualified=body.qualified,
                preferred=body.preferred or None)
            if isinstance(result, allocator.Lease):
                allocator.append_event(c, lease=result, request_id=body.request_id,
                                       at=now, action='reserved')
                row = c.execute("""SELECT a.tier, l.expires_at FROM pool_leases l JOIN accounts a USING(account_id)
                                   WHERE l.site=? AND l.lease_id=?""", (body.site, result.lease_id)).fetchone()
                return {'lease_id': result.lease_id, 'account_id': result.account_id,
                        'seat': result.seat, 'site': result.site, 'tier': row['tier'],
                        'expires_at': row['expires_at']}
            return result

        result = await db.run(reserve)
        if isinstance(result, runtime.Owner):
            # 这个号被另一个未过期实例持有。回到期时间，不回持有者身份。
            return JSONResponse(
                {'error': 'account_in_use',
                 'detail': 'another instance is serving this account',
                 'lease_until': result.lease_until},
                status_code=409)
        if isinstance(result, allocator.Refused):
            status = 409 if result.reason == 'sold_out' else 403
            return JSONResponse({'error': result.reason, 'detail': result.detail},
                                status_code=status)
        return result

    @app.get('/internal/alloc/public-deadline', dependencies=[Depends(internal)])
    async def public_deadline(lease_id: Annotated[str, Query(min_length=1, max_length=128)],
                              account_id: Annotated[str, Query(min_length=1, max_length=64)]):
        def lookup(c):
            row = c.execute("""SELECT expires_at,released_at FROM pool_leases
                WHERE site='public' AND lease_id=? AND account_id=?""", (lease_id,account_id)).fetchone()
            return min(row['expires_at'],row['released_at'] or row['expires_at']) if row else None
        return {'expires_at': await db.read(lookup)}

    @app.post('/internal/alloc/release', dependencies=[Depends(internal)])
    async def alloc_release(body: AllocRelease):
        def release(c):
            row = c.execute(
                "SELECT account_id, seat FROM pool_leases"
                " WHERE site=? AND lease_id=?", (body.site, body.lease_id)).fetchone()
            if body.instance_id and row is not None:
                # 只有当时那个号的 owner 才能把席位还回来。租约和运行态是
                # 两条记录，但它们指向同一个号：把一个归别人写的号上的席位
                # 释放掉，会让分配器把一个正在被别的实例使用的号再卖一次。
                conflict = runtime.conflict_on(c, row[0], body.instance_id,
                                               clock.now())
                if conflict is not None:
                    return conflict
            if row and pool_store.SqliteStore(c).release(lease_id=body.lease_id):
                allocator.append_event(
                    c, lease=allocator.Lease(lease_id=body.lease_id,
                                            account_id=row[0], seat=row[1], site=body.site),
                    request_id=body.lease_id, at=clock.now(), action='released')
            return {'released': bool(row)}

        result = await db.run(release)
        if isinstance(result, runtime.Owner):
            return JSONResponse(
                {'error': 'not_owner',
                 'detail': 'another instance is serving this account',
                 'lease_until': result.lease_until},
                status_code=409)
        return result

    @app.get('/internal/alloc/borrowable', dependencies=[Depends(internal)])
    async def alloc_borrowable(instance_id: str = ''):
        """公益目录用的"现在能借哪些号"。

        只返回**大类仍有可借余额**且自身有空位的账号。按类判断是关键：
        一个账号自身空着，但它所在大类只剩水位，公益仍然不能借。

        `instance_id` 可选：带了就剔除被其他未过期实例写着的号。不带时
        结果与改动前完全一致（兼容期）。
        """
        from . import capacity as seats_model
        from . import pool_store

        def snapshot(c):
            # 公益看到的是**全部活号**：有商业策略的能被商业买走，没有的
            # （Free 车队、暂不上市的号）只能借给公益。两者都在这里列出来。
            store = pool_store.SqliteStore(c, include_public=True)
            accounts = list(store.accounts())
            if instance_id:
                blocked = runtime.blocked_accounts_on(c, instance_id, clock.now())
                accounts = [a for a in accounts if a.account_id not in blocked]
            by_category = seats_model.category_view(
                accounts, reserve=public_pool_policy.reserve_on(c))
            out = []
            from . import serviceability
            for account in accounts:
                if not account.healthy:
                    continue
                if account.capacity - account.occupied <= 0:
                    continue
                # 号还活着 ≠ 现在能用。凭据对不上、档案损坏的号在镜像是打不开的，
                # 借给公益只会让用户点进去看到错误页。
                if serviceability.serviceable_on(c, account.account_id) is None:
                    continue
                category = by_category.get(account.category)
                if category is None or category.borrowable <= 0:
                    continue
                tier = account.category.split(':', 1)[0]
                out.append({'account_id': account.account_id, 'tier': tier,
                            'capacity': account.capacity,
                            'occupied': account.occupied})
            return out

        return {'accounts': await db.read(snapshot)}

    @app.get('/internal/alloc/directory', dependencies=[Depends(internal)])
    async def alloc_directory(site: str = 'public'):
        """公益目录的完整号表：把"有哪些号"和"现在能不能进"分开。

        `borrowable` 只列还有余额的大类。某个大类一旦只剩预留水位，它的号就
        从目录里全部消失，页面报"暂无账号"——可号还在、也有人坐着。本端点列出
        **全部可服务的号**，每个号带 `can_enter`，页面据此显示 used/total。

        `quota` 是分母，只扣商业占用，所以公益借走席位不会让分母缩水；
        `available` 才是分子余量。
        """
        if site not in ('public', 'commercial'):
            raise HTTPException(422)
        from . import pool_store, serviceability

        def snapshot(c):
            at = clock.now()
            # 与分配器同源：`for_site` 决定公益是否把没有商业策略的活号算进来。
            store = pool_store.SqliteStore(c, now=lambda: at).for_site(site)
            reserve = public_pool_policy.reserve_on(c) if site == 'public' else 0
            groups: dict[str, dict] = {}
            out = []
            for account in store.accounts():
                # 死号、不可服务的号两边都不出现：借出去只会让用户看到错误页。
                if not account.healthy:
                    continue
                if serviceability.serviceable_on(c, account.account_id) is None:
                    continue
                public = pool_store.public_occupied_on(c, account.account_id, at)
                # `account.occupied` 就是 `commerce.occupied_on`，它已经包含公益
                # 租约（见 `pool_store.occupied_on`）。商业占用要减掉公益那一份，
                # 否则同一个席位在两侧各算一次。
                commercial = account.occupied - public
                free = account.capacity - commercial - public
                group = groups.setdefault(account.category, {
                    'category': account.category,
                    'seat_count': int(account.category.split(':', 1)[1]),
                    'capacity': 0, 'commercial_occupied': 0, 'public_occupied': 0,
                    'reserve': reserve})
                group['capacity'] += account.capacity
                group['commercial_occupied'] += commercial
                group['public_occupied'] += public
                out.append({
                    'account_id': account.account_id,
                    'tier': account.category.split(':', 1)[0],
                    'category': account.category,
                    'capacity': account.capacity,
                    'commercial_occupied': commercial,
                    'public_occupied': public,
                    'free': free,
                    # 先占位；大类余额算出来之后再回填。
                    'can_enter': False})
            categories = []
            available: dict[str, int] = {}
            for name in sorted(groups):
                group = groups[name]
                quota = max(0, group['capacity'] - group['commercial_occupied']
                            - reserve)
                headroom = max(0, quota - group['public_occupied'])
                available[name] = headroom
                categories.append({**group, 'quota': quota, 'available': headroom})
            # `can_enter` 还取决于大类是否还有余额：大类满了，号再空也进不去。
            for account in out:
                account['can_enter'] = (account['free'] > 0
                                        and available[account['category']] > 0)
            return {'site': site, 'categories': categories, 'accounts': out,
                    'lease_max_seconds': pool_store.PUBLIC_LEASE_SECONDS}

        return await db.read(snapshot)

    @app.get('/internal/alloc/view', dependencies=[Depends(internal)])
    async def alloc_view(site: str = 'public'):
        if site not in ('public', 'commercial'):
            raise HTTPException(422)
        rows = await db.read(lambda c: allocator.Allocator(
            pool_store.SqliteStore(c), reserve=public_pool_policy.reserve_on(c)).view(site))
        return {'site': site, 'categories': [
            {'category': name, 'capacity': v.capacity, 'occupied': v.occupied,
             'reserve': v.reserve, 'borrowable': v.borrowable}
            for name, v in sorted(rows.items())]}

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
    import json
    import os

    from .environment import validate
    root=os.environ['MIRROR_CONTROL_STATE']
    origin=os.environ['MIRROR_CONTROL_ORIGIN']
    mirror_origin=os.environ['MIRROR_PUBLIC_ORIGIN']
    path=validate(root,origin,mirror_origin)
    clients=json.loads(os.environ.get('MIRROR_CLIENTS_JSON','{}'))
    return build(Db(path),origin=origin,mirror_origin=mirror_origin,
                 entry_key=os.environ['MIRROR_INTERNAL_KEY'],clients=clients,
                 health_mirror_url=os.environ.get('MIRROR_HEALTH_URL',''))
