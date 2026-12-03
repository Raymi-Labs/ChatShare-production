"""注册、登录、登出、验证邮箱、找回密码的页面与表单处理。

业务规则一行都不在这里——全在 `chatshare.site.auth`。这里只做三件事：
把表单取值翻译成调用、把异常翻译回页面上的一句话、把结果渲染成 HTML。

**表单失败一律回到同一个页面并带上原因，不返回 JSON。** 浏览器里的表单提交
拿到 JSON 是用户看不懂的一屏文字，等于把报错吞掉。

`Denied` 必须在这里自己接住：app.py 的异常处理器看到 `Accept: text/html`
会跳登录页，那对「密码不对」这类场景是错的——用户会莫名其妙地回到登录页，
看不到原因。
"""
from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse

from chatshare import clock, config, ids
from chatshare.commerce import benefits
from chatshare.errors import ChatShareError, Denied
from chatshare.site import auth, session
from chatshare.site.deps import DbDep, MaybeUserDep, UserDep
from chatshare.site.mailer import MailError
from chatshare.site.templates import render

router = APIRouter()

# 找回密码对任何邮箱都回同一句话：区分开就等于送出「这个邮箱注册没有」的查询器。
RESET_SAID = "如果这个邮箱注册过，重置链接已经发出去了。请查收邮件——没有就看看垃圾邮件。"


def _ip_digest(request: Request) -> str:
    """只留摘要。我们不缺「是不是同一个来源」，缺的是不留明文 IP 的理由。"""
    host = request.client.host if request.client else ""
    return ids.digest(host) if host else ""


def _user_agent(request: Request) -> str:
    return request.headers.get("user-agent", "")


def _sign_in(response, result: auth.LoginResult) -> None:
    """把会话写进 cookie。

    `secure` 跟着 site_origin 走：本地 http 调试时置 True 会让浏览器直接丢掉
    这个 cookie，表现成「登录了但一直是未登录」，很难查。
    """
    response.set_cookie(
        session.COOKIE_NAME,
        result.sid,
        max_age=max(0, result.expires_at - clock.now()),
        httponly=True,
        samesite="lax",
        secure=config.settings.site_origin.startswith("https://"),
        path="/",
    )


def _local_path(value: str, fallback: str) -> str:
    """只接受站内路径。

    不校验的话 `?next=https://evil.example` 会把刚登录的用户送到别人站上，
    而他那会儿刚输过密码——这正是钓鱼最想要的落点。
    """
    if value.startswith("/") and not value.startswith("//"):
        return value
    return fallback


async def _try_redeem(db, user_id: str, code: str) -> bool:
    """注册时顺手填的活动码。填错不该挡住注册，所以失败只回一个标记。"""
    cleaned = code.strip()
    if not cleaned:
        return True
    try:
        await benefits.redeem(db, user_id, cleaned, now=clock.now())
    except ChatShareError:
        return False
    return True


async def _try_bind(db, ref: str, user_id: str) -> None:
    """把邀请关系记下来。邀请码就是邀请人的 user_id。

    邀请链接坏了不该挡住注册——用户是为了用产品来的，不是为了替谁记账。
    绑定失败只意味着这份邀请不算数（`referrals` 上 UNIQUE(invitee_id) 兜住重复绑定）。
    """
    if not ref or ref == user_id:
        return
    try:
        await benefits.bind(db, ref, user_id, now=clock.now())
    except ChatShareError:
        pass


# ---------------------------------------------------------------- 注册


@router.get("/register")
async def register_page(request: Request, user: MaybeUserDep, ref: str = ""):
    if user is not None:
        return RedirectResponse("/dashboard", status_code=303)
    return render(request, "register.html", user=None, email="", code="", ref=ref)


@router.post("/register")
async def register_submit(
    request: Request,
    db: DbDep,
    email: str = Form(""),
    password: str = Form(""),
    code: str = Form(""),
    ref: str = Form(""),
):
    try:
        user_id = await auth.register(db, email, password)
    except MailError:
        # 号已经建好了，只是验证信没发出去（SMTP 未配置或上游拒收）。
        # 这里不能吞掉：用户会一直等一封不会来的信。先让他进来，页面上告诉他重发。
        try:
            result = await auth.login(db, email, password)
        except ChatShareError:
            return render(request, "register.html", status_code=502, user=None,
                          email=email, code=code, ref=ref,
                          error="账号已创建，但验证邮件没能发出去，请稍后在登录页重试。")
        response = RedirectResponse("/dashboard?mail=failed", status_code=303)
        _sign_in(response, result)
        return response
    except ChatShareError as exc:
        return render(request, "register.html", user=None, email=email, code=code,
                      ref=ref, error=str(exc))

    result = await auth.login(db, email, password)
    ok = await _try_redeem(db, user_id, code)
    await _try_bind(db, ref, user_id)

    response = RedirectResponse(
        "/dashboard?registered=1" + ("" if ok else "&promo=bad"), status_code=303)
    _sign_in(response, result)
    return response


# ---------------------------------------------------------------- 登录


@router.get("/login")
async def login_page(request: Request, user: MaybeUserDep, next: str = "",
                     reset: str = "", verified: str = ""):
    if user is not None:
        return RedirectResponse("/dashboard", status_code=303)
    return render(request, "login.html", user=None, email="",
                  next=_local_path(next, "/dashboard"),
                  reset=bool(reset), verified=bool(verified))


@router.post("/login")
async def login_submit(
    request: Request,
    db: DbDep,
    email: str = Form(""),
    password: str = Form(""),
    next: str = Form(""),
):
    try:
        result = await auth.login(db, email, password,
                                  user_agent=_user_agent(request),
                                  ip_digest=_ip_digest(request))
    except ChatShareError as exc:
        return render(request, "login.html", user=None, email=email,
                      next=_local_path(next, "/dashboard"), error=str(exc))

    response = RedirectResponse(_local_path(next, "/dashboard"), status_code=303)
    _sign_in(response, result)
    return response


@router.post("/logout")
async def logout(request: Request, db: DbDep, user: UserDep):
    await auth.logout(db, user.sid)
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(session.COOKIE_NAME, path="/")
    return response


# ---------------------------------------------------------------- 验证邮箱


@router.get("/verify")
async def verify(request: Request, db: DbDep, user: MaybeUserDep, token: str = ""):
    if not token:
        return render(request, "notice.html", status_code=400, user=user,
                      title="验证链接不完整",
                      message="这封信里的链接少了一段。请到概览页重新发送验证邮件。")
    try:
        user_id = await auth.verify_email(db, token)
    except ChatShareError as exc:
        return render(request, "notice.html", status_code=400, user=user,
                      title="这个链接用不了", message=str(exc))

    if user is not None and user.user_id == user_id:
        # 同一个浏览器里点的链接，直接落到概览页——PRD 02：验证完成后进 Dashboard。
        return RedirectResponse("/dashboard?verified=1", status_code=303)
    return RedirectResponse("/login?verified=1", status_code=303)


@router.post("/verify/resend")
async def resend_verify(db: DbDep, user: UserDep):
    try:
        await auth.issue_verify(db, user.user_id, user.email)
    except MailError:
        return RedirectResponse("/dashboard?mail=failed", status_code=303)
    return RedirectResponse("/dashboard?mail=sent", status_code=303)


# ---------------------------------------------------------------- 找回密码


@router.get("/forgot")
async def forgot_page(request: Request, user: MaybeUserDep, sent: str = ""):
    if user is not None:
        return RedirectResponse("/dashboard", status_code=303)
    return render(request, "forgot.html", user=None, sent=bool(sent), said=RESET_SAID)


@router.post("/forgot")
async def forgot_submit(db: DbDep, email: str = Form("")):
    try:
        await auth.request_reset(db, email)
    except MailError:
        # 信没发出去要如实说。但只对「这个邮箱确实注册过」才说得出口——
        # 对不存在的邮箱也说发信失败，就等于泄露了它不存在。
        pass
    return RedirectResponse("/forgot?sent=1", status_code=303)


@router.get("/reset")
async def reset_page(request: Request, user: MaybeUserDep, token: str = ""):
    if not token:
        return render(request, "notice.html", status_code=400, user=user,
                      title="重置链接不完整",
                      message="这封信里的链接少了一段。请重新申请一次。")
    return render(request, "reset.html", user=user, token=token)


@router.post("/reset")
async def reset_submit(
    request: Request,
    db: DbDep,
    token: str = Form(""),
    password: str = Form(""),
):
    try:
        await auth.reset_password(db, token, password)
    except ChatShareError as exc:
        return render(request, "reset.html", status_code=400, user=user, token=token,
                      error=str(exc))
    return RedirectResponse("/login?reset=1", status_code=303)
