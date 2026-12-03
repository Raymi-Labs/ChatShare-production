"""应用装配：依赖、后台任务、路由挂载。

## 两种「谁在登录」

`viewer` 是「有就给、没有就 None」，给落地页和商品页用——它们对匿名用户
和登录用户都要正常显示，只是内容不同。

`must` 是「没登录就跳去登录页」。它靠抛 `HTTPException(303)` 实现，
所以**忘了登录检查这件事不会静默通过**：路由签名里写了 `must` 才拿得到用户。

## 后台任务只有一个循环

关超时订单、结算到期、扫票据、清会话——四件事都在同一个 60 秒循环里。
分成四个定时器没有好处：它们都很快，而一个循环只有一个地方会出错。

**每一轮都包在 try 里**：一次失败不能让循环退出。它退出了之后，
订单会永远停在待支付，而没有任何报错——这是最坏的那种坏法。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import (admins, audit, clock, deletion, entry, health, heartbeat, ids,
               mirror, offers, orders, requestlog, sessions, tokens, web)
from . import entitlements as ents
from .config import settings
from .db import Db
from .errors import CarpoolError
from .render import render

log = logging.getLogger("carpool")

# 后台循环的间隔。订单超时是 15 分钟，所以 60 秒的精度绰绰有余；
# 更密只是多做无用功。
SWEEP_SECONDS = 60

# 体检那一轮还在跑的时候，下一轮直接跳过（见 `_health_once`）。
_health_busy = False

# 后台按了「现在探一次」的号。下一轮体检会带上它们，**不等排期**——
# 但也不在一个 HTTP 请求里同步跑（一次探活最长 40 秒）。
_health_requested: set[str] = set()


def request_health_probe(account_id: str) -> None:
    """把号排进下一轮体检。见 `_health_requested`。"""
    if account_id:
        _health_requested.add(account_id)

db = Db(settings.db_path)


async def _write_log(request_id: str, method: str, path: str, status: int,
                     ms: int, ip: str) -> None:
    """写一行请求日志。失败只记日志——**日志写不进去不该影响任何事**。"""
    try:
        from .observability.storage import store_for
        from .logging import Event, safe_path
        await asyncio.to_thread(store_for(db).submit, Event(
            'site', 'ingress', 'http.response', ok=int(200 <= status < 400),
            request_id=request_id, ip=ip, duration_ms=ms, method=method,
            path=path, status=status, detail=f"{method} {safe_path(path)} → {status}"))
    except Exception:                          # noqa: BLE001
        log.warning("请求日志写入失败", exc_info=True)


async def viewer(request: Request) -> sessions.Session | None:
    """当前登录者，没有就 None。"""
    sid = request.cookies.get(sessions.COOKIE)
    if not sid:
        return None
    # 走写事务是因为 `resolve_on` 会滑动续期。它有 5 分钟节流，
    # 所以绝大多数请求进去只是读一行就出来。
    return await db.run(lambda c: sessions.resolve_on(c, sid, clock.now()))


async def must(request: Request) -> sessions.Session:
    """当前登录者，没有就跳登录页。

    用 303 而不是 401：这是给浏览器看的页面，不是 API。
    401 会让用户看到一个空白的错误页，而他要的是登录框。
    """
    who = await viewer(request)
    if who is None:
        raise HTTPException(status_code=303, headers={"location": "/login"})
    return who


async def _sweep_once() -> None:
    now = clock.now()
    closed = await db.run(lambda c: orders.close_expired_on(c, now))
    expired, freed = await db.run(lambda c: ents.settle_expiries_on(c, now))
    swung, gone = await db.run(lambda c: deletion.due_on(c, now))
    swept = await db.run(lambda c: entry.sweep_on(c, now))
    purged = await db.run(lambda c: sessions.purge_on(c, now))
    purged += await db.run(lambda c: admins.session_purge_on(c, now))
    purged += await db.run(lambda c: tokens.purge_on(c, now))
    # 日志 14 天、审计 365 天。两个保留期不一样，因为它们回答的问题不一样：
    # 日志是「刚才那次为什么失败」，审计是「上周那次改动是谁做的」。
    # Legacy request rows remain read-only; telemetry retention runs separately.
    purged += await db.run(lambda c: audit.purge_on(c, now, keep_days=365))
    purged += await db.run(lambda c: health.purge_events_on(c, now))

    # 位子放出来了，让镜像忘掉上一个人的内容。**在事务外面做**——
    # 它是一次网络往返，而写事务是串行的。
    #
    # 注销放掉的席位走同一条路：忘了通知的话，下一个人买进来会看到
    # 上一个注销者的对话——那正是「账号已经删掉了」这件事最不该有的后果。
    await mirror.flush_releases(db)

    # **无条件写心跳**，不是「做了事才写」：只在实际清理了东西的时候才写的话，
    # 一个安静的站点在状态页上看起来就是「对账任务卡住了」，而那是最不该误报的一页。
    note = (f"关单 {closed} · 到期 {expired} · 放座 {len(freed)} · 注销 {swung} "
            f"· 票据与日志 {purged}")
    await db.run(lambda c: heartbeat.beat_on(c, now, note))

    if closed or expired or freed or swept or purged or swung:
        log.info("sweep: 关单 %d 到期 %d 放座 %d 注销 %d 票据 %d 清理 %d",
                 closed, expired, len(freed), swung, swept, purged)


async def _health_once() -> None:
    """一轮体检：挑出到期的号，逐个问镜像。

    **独立于 `_sweep_once` 运行**（见 `_sweeper`）：一次探活要跨太平洋过代理，
    最长 40 秒；放进扫里面会把关单和到期结算一起拖住，而那些是有时限的。
    """
    global _health_busy
    if _health_busy or not settings.mirror_ready:
        return
    _health_busy = True
    try:
        now = clock.now()
        forced = set(_health_requested)
        _health_requested.clear()
        due = await db.read(lambda c: health.due_on(c, now))
        for account_id in forced:
            if account_id not in due:
                due.append(account_id)
        if not due:
            # 没到期的号也要跳一次：否则「体检停了」和「这一轮没有号要探」
            # 在页面上长得一模一样。
            await db.run(lambda c: heartbeat.beat_on(
                c, now, "本轮没有到期的号", name=heartbeat.HEALTH))
            return

        sem = asyncio.Semaphore(2)

        async def one(account_id: str) -> str:
            async with sem:
                probe = await mirror.probe(account_id)
                if probe is None:
                    await db.run(lambda c: health.record_probe_failed(
                        c, account_id, "镜像不可达", clock.now()))
                    return "probe_failed"
                return await db.run(lambda c: health.record_on(
                    c, account_id, probe, clock.now()))

        states = await asyncio.gather(*(one(a) for a in due))
        tally: dict[str, int] = {}
        for state in states:
            tally[state] = tally.get(state, 0) + 1
        note = " · ".join(f"{state} {count}" for state, count in tally.items())
        await db.run(lambda c: heartbeat.beat_on(
            c, clock.now(), note, name=heartbeat.HEALTH))
        log.info("health: 探了 %d 个（%s）", len(due), note)
    except Exception:                       # noqa: BLE001
        # 一轮失败不能让体检停下来；下一轮接着探同一个号（next_due 没变）。
        log.exception("health 这一轮失败了")
    finally:
        _health_busy = False


async def _sweeper() -> None:
    while True:
        await asyncio.sleep(SWEEP_SECONDS)
        try:
            await _sweep_once()
        except Exception:                      # noqa: BLE001
            # 一轮失败不能让循环退出——见模块文档。
            log.exception("sweep 这一轮失败了，下一轮继续")
        # 体检是**发出去就不等**，理由见 `_health_once`。自己带忙标志，
        # 所以上一轮还没回来时这一轮直接跳过。
        asyncio.create_task(_health_once())


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    db.migrate()
    db.write_now(offers.sync_on)
    log.info("carpool 启动：%s", settings.describe())
    # 启动时先扫一遍：进程停了一段时间的话，有一批订单早就该关了。
    await _sweep_once()
    task = asyncio.create_task(_sweeper())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def build() -> FastAPI:
    # docs / openapi 关掉：这是给人看的网站，不是 API 服务，
    # 而 /docs 会把所有内部接口连同参数一起列出来。
    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")),
              name="static")

    @app.middleware("http")
    async def _log_request(request: Request, call_next):
        """给每个请求一个号，记一行，并把号回给浏览器。

        **号要回给用户**（响应头，和出错页面上的那一行）：他报障时念的就是它，
        而客服拿它去 `/admin/logs` 能查到这一次请求在两边留下的行。

        这一行是**同步写的**（`await`），不是扔一个后台任务。

        试过后台任务：省下的那一次写入（亚毫秒）换来的是
        「刚发生的事可能查不到」——而用户报障时问的正是**刚才**那一次。
        一次报告查不到结果的日志，和没有日志的区别很小。

        `/static/` 不记：一个页面会带出十几个静态请求，把它们混进来之后
        「按请求号查」的结果里全是噪音。
        """
        started = time.monotonic()
        request_id = getattr(request.state, "request_id", None) or ids.request_id()
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-Id"] = request_id

        path = request.url.path
        # TraceMiddleware owns the durable request envelope and legacy
        # request_log projection; do not write the same response twice.
        return response

    @app.exception_handler(CarpoolError)
    async def _business_error(request: Request, exc: CarpoolError):
        """业务拒绝：**渲染一个页面，不是一段纯文本**。

        `errors.py` 里每条消息都是写给用户看的中文，所以这里不需要翻译表。
        但纯文本 400 会让用户卡在一个没有导航的白屏上——他下一步要能回去。

        状态码 400 而不是 500：这些不是故障，是「这件事现在做不了」。

        `/internal/` 下面的调用方是镜像，不是浏览器——给它一页 HTML
        是在让另一个进程去解析我们的排版。按调用方的语言回答。
        """
        log.info("业务拒绝 %s: %s", request.url.path, exc)
        if request.url.path.startswith("/internal/"):
            return JSONResponse({"error": str(exc)}, status_code=400)
        return render(request, "oops.html", user=await viewer(request),
                      status_code=400, reason=str(exc),
                      request_id=getattr(request.state, "request_id", ""))

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception):
        """真出了没预料到的错：**给用户一个号，而不是一个白屏**。

        号写在页面上（`oops.html`），用户念给客服，客服在 `/admin/logs`
        按它查到这一次请求。没有这个号的话，「刚才点了没反应」是一句
        查不了的话。

        异常本身**原样往上抛给日志**：`log.exception` 里有堆栈，
        而页面上只有一句人话。
        """
        log.exception("未处理的错误 %s", request.url.path)
        if request.url.path.startswith("/internal/"):
            return JSONResponse({"error": "internal error"}, status_code=500)
        return render(request, "oops.html", user=await viewer(request),
                      status_code=500, reason="我们这边出了点问题，已经记下来了。",
                      request_id=getattr(request.state, "request_id", ""))

    from . import (routes_admin, routes_auth, routes_internal, routes_pages,
                   routes_shop)
    app.include_router(routes_pages.router)
    app.include_router(routes_auth.router)
    app.include_router(routes_shop.router)
    from . import observability, console
    observability.install(app, lambda: db, settings)
    console.install(app)
    app.include_router(routes_internal.router)
    app.include_router(routes_admin.router)
    return app


app = build()
