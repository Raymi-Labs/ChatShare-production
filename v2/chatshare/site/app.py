"""站点应用。

三件事在这里定死，别的模块不用再管：

1. **异常到响应的映射**。业务代码只抛 `chatshare.errors` 里的异常，这里统一
   翻译成状态码。没有这一层，每个路由都要写一遍 try/except，写法就会各不一样。
2. **跨站请求的闸门**。所有改状态的方法都要求 `Origin` 是本站。
3. **启动时迁移数据库**——迁移失败就不要启动，带病运行的代价比不启动大得多。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from chatshare import config
from chatshare.db import Db
from chatshare.errors import (
    AccountUnavailable,
    ChatShareError,
    Conflict,
    Cooling,
    Denied,
    NoCapacity,
    NotFound,
    OrderClosed,
    PaymentRejected,
)

# 业务异常 → HTTP 状态码。缺一个就会漏成 500，而 500 对用户是「我们坏了」。
_STATUS = {
    NotFound: 404,
    Denied: 403,
    Conflict: 409,
    NoCapacity: 409,
    AccountUnavailable: 503,
    PaymentRejected: 402,
    OrderClosed: 409,
}

_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _origin_ok(request: Request) -> bool:
    """改状态的请求必须来自本站。

    SameSite=Lax 已经挡住了绝大多数跨站提交，这一层是补上它的缺口
    （老浏览器、以及将来 cookie 策略变化）。**只看 Origin，不看 Referer**：
    Referer 会被隐私设置裁掉，用它做安全判断等于随机放行。
    """
    origin = request.headers.get("origin")
    if origin is None:
        # 同源的普通表单提交不带 Origin。这里放行是有意的：
        # 浏览器在所有跨站请求上都会带 Origin，所以「没有 Origin」不等于「跨站」。
        return True
    expected = urlsplit(config.settings.site_origin)
    got = urlsplit(origin)
    return (got.scheme, got.netloc) == (expected.scheme, expected.netloc)


def create_app(db: Db | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        database = db or Db(config.settings.db_path)
        database.migrate()
        # 商品目录跟着启动走。**新建的库里 offers 是空的**，不播种的话商店页
        # 打开就是一张空表——而这个错误只在全新部署时出现，正是最容易漏掉的那种。
        # `sync` 是幂等的：已存在的按源码目录价更新，不会重复插入。
        from chatshare.commerce import offers
        await offers.sync(database)
        app.state.db = database
        # 后台任务。**只有主站进程该把它打开**（`RUN_SCHEDULER=1`），
        # 聊天域不带这个开关——详见 `ops/scheduler.start`。
        from chatshare.ops import scheduler
        app.state.scheduler = await scheduler.start(app)
        yield
        if app.state.scheduler is not None:
            app.state.scheduler.cancel()
        database.close_all()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.method in _UNSAFE_METHODS and not _origin_ok(request):
            return JSONResponse({"error": "跨站请求被拒绝"}, status_code=403)
        return await call_next(request)

    @app.exception_handler(Cooling)
    async def on_cooling(request: Request, exc: Cooling):
        """闸口拒绝放行的唯一出口。

        **必须返回 429 和一个明确的「几点可以再试」**，不能包装成 500，
        也不能包装成空成功——PRD 第 50 题：15 秒内要给原因和重试。
        """
        return JSONResponse(
            {"error": "服务繁忙，请稍后重试。", "reason": exc.reason,
             "retry_at": exc.retry_at},
            status_code=429,
        )

    @app.exception_handler(ChatShareError)
    async def on_business_error(request: Request, exc: ChatShareError):
        if isinstance(exc, Denied) and "text/html" in request.headers.get("accept", ""):
            # 页面请求被拒跳登录页，接口请求才返回 403。
            # 判断依据是 `Accept` 里有没有 `text/html`——浏览器导航会有，fetch 不会有。
            return RedirectResponse(f"/login?next={request.url.path}", status_code=303)
        status = next((code for kind, code in _STATUS.items()
                       if isinstance(exc, kind)), 400)
        return JSONResponse({"error": str(exc)}, status_code=status)

    @app.get("/healthz")
    async def healthz(request: Request):
        """给容器和负载均衡用的探活。

        **只验「这个进程能不能读库」**，不验上游。上游挂了是号池的事，
        不是这个进程该被重启的理由——把它算进来会让官方一次抖动
        触发全站容器重启，那比抖动本身严重得多。
        """
        db: Db = request.app.state.db

        def probe(conn):
            return conn.execute("SELECT 1").fetchone()[0]

        try:
            await db.run_read(probe)
        except Exception as exc:                      # noqa: BLE001
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)
        return JSONResponse({"ok": True})

    _register_routes(app)

    static_dir = config.settings.data_dir / "static"
    static_dir.mkdir(parents=True, exist_ok=True)
    # 站点自己的资源（图标、样式）。官方的静态资源走另一条路（方案 6.4）。
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

    return app


def _register_routes(app: FastAPI) -> None:
    from chatshare.site import (routes_account, routes_admin, routes_auth,
                               routes_chat, routes_pages, routes_pay)

    app.include_router(routes_auth.router)
    app.include_router(routes_pages.router)
    app.include_router(routes_account.router)
    app.include_router(routes_pay.router)
    app.include_router(routes_admin.router)
    app.include_router(routes_chat.router)
    # 管理后台「没登录」要跳管理登录页，不能跳到用户登录页，
    # 所以它自己带一个异常处理器。
    routes_admin.register_exception_handler(app)
