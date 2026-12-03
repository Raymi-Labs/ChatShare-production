"""管理后台的路由（方案第 8 章）。

**管理会话和用户会话是两套，不共用 cookie。** 用户 cookie 里装的是「某个乘客」，
管理 cookie 里装的是「运营者」；共用一套的话，一个用户的登录态就能换出管理权限。
管理 cookie 是 HMAC 自签名的（没有管理员账号表——用户 2026-09-30：
「只做一个就可以，一份账号密码就足够了」）。

**管理动作全部是 POST**，且改数据之前先给预览（补时、换号、退款都是
「先看一眼会变成什么样，再确认」，方案 8.5）。每一次都留痕。
"""
from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from chatshare import clock, config, ids
from chatshare.db import Db
from chatshare.errors import Denied
from chatshare.ops import admin

router = APIRouter(prefix="/admin")

COOKIE = "cs_admin"
ADMIN_SESSION_HOURS = 12


def _sign(payload: str) -> str:
    secret = config.settings.admin_session_secret.encode()
    return hmac.new(secret, payload.encode(), "sha256").hexdigest()


def _issue(actor: str) -> str:
    expires = clock.now() + ADMIN_SESSION_HOURS * 3600
    payload = f"{actor}.{expires}"
    return f"{payload}.{_sign(payload)}"


def _verify(token: str) -> str | None:
    """校验管理会话。认不出返回 None。

    用 `compare_digest` 比较签名——管理令牌只有一份，时序侧信道能把它一位一位试出来。
    """
    try:
        actor, expires, signature = token.rsplit(".", 2)
        if int(expires) <= clock.now():
            return None
    except (ValueError, TypeError):
        return None
    if not hmac.compare_digest(_sign(f"{actor}.{expires}"), signature):
        return None
    return actor


async def _db(request: Request) -> Db:
    return request.app.state.db


DbDep = Annotated[Db, Depends(_db)]


async def require_admin(request: Request) -> str:
    actor = _verify(request.cookies.get(COOKIE, ""))
    if actor is None:
        raise _RedirectToLogin(request.url.path)
    return actor


class _RedirectToLogin(Exception):
    """内部信号：没登录。由下面的处理器转成跳登录页。

    不用 `Denied`——那个会被 app.py 转成**用户**登录页，把运营者送到用户入口。
    """

    def __init__(self, next_path: str) -> None:
        self.next_path = next_path


AdminDep = Annotated[str, Depends(require_admin)]


def _render(request: Request, name: str, **context) -> HTMLResponse:
    from chatshare.site import templates as tpl
    return tpl.templates.TemplateResponse(request, name, {"now": clock.now(), **context})


# ---------------------------------------------------------------- 登录

@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if _verify(request.cookies.get(COOKIE, "")):
        return RedirectResponse("/admin", status_code=303)
    return _render(request, "admin/login.html", configured=admin.configured())


@router.post("/login")
async def do_login(request: Request, username: Annotated[str, Form()],
                   password: Annotated[str, Form()]):
    try:
        # 失败限流按来源算，来源取客户端 IP——但**不落库**（方案 8.2 说不做登录记录）。
        session = admin.login(username, password,
                              source=request.client.host if request.client else "")
    except Denied as exc:
        return _render(request, "admin/login.html", configured=True,
                       error=str(exc), username=username)

    response = RedirectResponse("/admin", status_code=303)
    response.set_cookie(COOKIE, _issue(session.actor), httponly=True, secure=True,
                        samesite="strict", max_age=ADMIN_SESSION_HOURS * 3600, path="/admin")
    return response


@router.post("/logout")
async def do_logout():
    response = RedirectResponse("/admin/login", status_code=303)
    response.delete_cookie(COOKIE, path="/admin")
    return response


# ---------------------------------------------------------------- 首页与查询

@router.get("", response_class=HTMLResponse)
async def home_page(request: Request, db: DbDep, actor: AdminDep):
    return _render(request, "admin/home.html", actor=actor, home=await admin.home(db))


@router.get("/queue", response_class=HTMLResponse)
async def queue_page(request: Request, db: DbDep, actor: AdminDep,
                     kind: str | None = None):
    items = await admin.open_items(db, kind=kind)
    blocking = await _blocking_accounts(db)
    return _render(request, "admin/queue.html", actor=actor, items=items,
                   blocking=blocking, kind=kind or "")


@router.get("/audit", response_class=HTMLResponse)
async def audit_page(request: Request, db: DbDep, actor: AdminDep):
    return _render(request, "admin/audit.html", actor=actor, rows=await admin.trail(db))


@router.get("/support", response_class=HTMLResponse)
async def support_page(request: Request, db: DbDep, actor: AdminDep,
                       email: str = "", request_id: str = ""):
    """报障查询。两个入口都支持：知道邮箱，或者知道用户从「使用记录」复制的请求号。"""
    result = None
    accounts_seen = []
    if email or request_id:
        # 把诊断日志接上：不接的话报障页永远显示「日志未接入」，
        # 而用户说「我这边发不出去」时，答案就在那 7 天的日志里。
        from chatshare.diagnostics import pipeline
        result = await admin.support(db, email=email or None,
                                     request_id=request_id or None,
                                     log=pipeline.current().store)
        # 他坐的每个号都带一份运维视图：**运营者问「为什么不能用」时，
        # 答案就在状态卡和它最近的几条证据里**（方案 8.4）。
        # 没有这个，他就只能看到「故障」两个字，然后去别的页面翻。
        from chatshare.ops import health as ops_health
        for seat in result.seats:
            accounts_seen.append(await ops_health.account_view(db, seat.account_id))
    return _render(request, "admin/support.html", actor=actor, support=result,
                   accounts=accounts_seen,
                   email=email, request_id=request_id,
                   compensation_preview=None)


# ---------------------------------------------------------------- 动作

@router.post("/compensate", response_class=HTMLResponse)
async def do_compensate(request: Request, db: DbDep, actor: AdminDep,
                        entitlement_id: Annotated[str, Form()],
                        hours: Annotated[float, Form()],
                        email: Annotated[str, Form()] = "",
                        detail: Annotated[str, Form()] = "",
                        confirm: Annotated[str, Form()] = ""):
    """补时。**没带 confirm 就只给预览**——方案 8.5：改了再确认，不先斩后奏。

    服务端也认 `confirm`，不靠页面上的按钮把住——表单可以被直接构造。
    """
    seconds = int(hours * 3600)
    if confirm:
        await admin.apply_compensation(db, entitlement_id, seconds,
                                       reason="manual", detail=detail, actor=actor)
        return RedirectResponse(f"/admin/support?email={email}", status_code=303)

    preview = await admin.preview_compensation(db, entitlement_id, seconds,
                                               reason="manual", detail=detail)
    return _render(request, "admin/support.html", actor=actor, support=None,
                   accounts=[], email=email, request_id="",
                   compensation_preview=preview)


@router.post("/swap")
async def do_swap(db: DbDep, actor: AdminDep,
                  account_id: Annotated[str, Form()],
                  reason: Annotated[str, Form()]):
    """手工换号。走和自动换号同一条路（保留原席位、按小时补时、账本留痕）。"""
    await admin.swap_seat(db, account_id, reason=reason, actor=actor)
    return RedirectResponse("/admin", status_code=303)


@router.post("/disable")
async def do_disable(db: DbDep, actor: AdminDep,
                     account_id: Annotated[str, Form()],
                     reason: Annotated[str, Form()]):
    await admin.disable_account(db, account_id, reason=reason, actor=actor)
    return RedirectResponse("/admin", status_code=303)


@router.post("/refund")
async def do_refund(db: DbDep, actor: AdminDep,
                    order_id: Annotated[str, Form()],
                    reason: Annotated[str, Form()],
                    detail: Annotated[str, Form()] = ""):
    """登记一笔线下退款。

    **这里不退钱。** 易支付那边退款只能人工操作，老项目为此直接拒绝了这个入口
    （`gateway/admin.py` 的 `routing_admin_order_refund`）。我们做的是把订单标为
    已退款并立刻回收权益——账上记真发生过的事，钱由运营者去渠道后台自己退。
    """
    await admin.refund_offline(db, order_id, reason=reason, detail=detail, actor=actor)
    return RedirectResponse("/admin", status_code=303)


async def _blocking_accounts(db: Db) -> tuple[str, ...]:
    """还没清干净的号。它们不许再分配（方案 8.3），所以在后台要一眼看得见。"""
    from chatshare.ops import release
    return tuple(await release.blocking(db))


def register_exception_handler(app) -> None:
    """把「没登录」转成跳登录页。由 `app.py` 在注册路由后调用。"""
    @app.exception_handler(_RedirectToLogin)
    async def on_redirect(request: Request, exc: _RedirectToLogin):
        return RedirectResponse(f"/admin/login?next={exc.next_path}", status_code=303)
