"""注册、登录、验证邮箱、找回密码、账户设置。

## 两个地方故意不告诉用户真相

**一、「忘记密码」永远说「邮件已发出」**，哪怕这个邮箱根本没注册过。
区分开就等于提供了一个查询接口：输一个邮箱，看它说什么，
就知道这个人是不是我们的用户。那是一份可以被批量跑出来的名单。

**二、登录失败只说「邮箱或密码不对」**，不说是哪一个不对。同上。

这两条都让「用户填错了邮箱」的体验差一点。接受，因为另一边的代价更大。

## 密码不设强度要求

PRD 明确要的。NIST SP 800-63B 也是这个方向：强度规则（必须有大写、
必须有数字）产出的是 `Password1!` 这种可预测的密码，和一句写在便签上的话。
只要一条底线——至少 6 位，挡住空密码和手滑。

## 改密码要重输当前密码

这是「拿到一个没锁屏的手机就能改掉密码」和「不能」的区别。
改完之后**所有会话一起吊销**，包括当前这个——然后立刻给当前浏览器
发一个新会话。用户的体验是「我还在登录」，而小偷的体验是「我被踢了」。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request

from . import clock, deletion, limits, mail, sessions, tokens, turnstile, users, web
from .render import render

log = logging.getLogger("carpool")
router = APIRouter()

# 密码的唯一要求。见模块文档。
MIN_PASSWORD = 6

# 注销确认框里要打的字。**要用户动手打两个字**，不是一个「我确定」的勾选：
# 勾选是可以不看就点的，而这两个字要先看懂它在说什么。
DELETE_WORD = "注销"


def _links_to(kind: str, token: str) -> str:
    from .config import settings
    path = "/verify" if kind == tokens.VERIFY else "/reset"
    return f"{settings.public_origin}{path}?t={token}"


def _too_fast(request: Request, action: str, back: str) -> web.Response | None:
    """频率限制。超了返回一个 303，没超返回 None。

    **在跑哈希之前调它。** 登录接口每试一次就是 10 万轮 pbkdf2，
    而限制器存在的理由之一就是不让一个循环把这台机器的 CPU 占满——
    挡在哈希后面等于没挡。
    """
    _, ip = web.client_of(request)
    if not limits.limiter.check(action, ip, clock.now()).ok:
        return web.to(back, "toofast")
    return None


async def _captcha(form, request: Request) -> bool:
    """人机验证。没配密钥时恒真（见 `turnstile.py`）。"""
    _, ip = web.client_of(request)
    # 上限给大：Turnstile 的令牌可以有 2KB 上下，截断它就等于永远验证不过。
    return await turnstile.verify(web.field(form, turnstile.FIELD, limit=4096), ip)


def _forget(request: Request, action: str) -> None:
    """成功了就把这一格清掉。见 `limits.py` 的「成功了要清账」。"""
    _, ip = web.client_of(request)
    limits.limiter.forget(action, ip)


# ---------------------------------------------------------------- 注册


@router.get("/register")
async def register_page(request: Request):
    from .app import viewer
    who = await viewer(request)
    if who is not None:
        # **把 `?m=` 带过去。** 不带的话，从邮件或外部点进来的 `/login?m=...`
        # 会先跳到概览、把那句话丢掉——用户看不到任何解释。实测踩到：
        # 撤销注销之后落到概览，而「账号恢复正常」那句话没了。
        return web.to("/dashboard", request.query_params.get("m"))
    return render(request, "register.html", user=None, here="register")


@router.post("/register")
async def register(request: Request):
    from .app import db
    blocked = _too_fast(request, "register", "/register")
    if blocked is not None:
        return blocked
    form = await request.form()
    if not await _captcha(form, request):
        return web.to("/register", "captcha")
    email = web.field(form, "email").lower()
    password = web.field(form, "password")

    if not email or not password:
        return web.to("/register", "empty")
    if len(password) < MIN_PASSWORD:
        return web.to("/register", "short")
    if "@" not in email or "." not in email.split("@")[-1]:
        # 只做这一点格式检查。真正的验证是那封信能不能收到——
        # 一个通过了正则的邮箱照样可能不存在。
        return web.to("/register", "empty")

    at = clock.now()
    agent, ip = web.client_of(request)

    def work(conn):
        if users.by_email_on(conn, email) is not None:
            return None, None
        user_id = users.create_on(conn, email, password, at)
        token = tokens.issue_on(conn, user_id, tokens.VERIFY, at)
        sid = sessions.create_on(conn, user_id, agent, ip, at)
        users.log_login_on(conn, email, True, "register", agent, ip, at)
        return sid, token

    sid, token = await db.run(work)
    if sid is None:
        return web.to("/register", "exists")

    # **先登录再发信。** 注册成功这件事已经成立了，不该因为 SMTP 抽风而回滚——
    # 用户已经有账号了，重发验证邮件是 Dashboard 上的一个按钮。
    response = web.to("/dashboard", "sent")
    web.set_session(response, sid)
    try:
        await mail.send_verify(email, _links_to(tokens.VERIFY, token))
    except mail.MailError:
        log.warning("注册验证邮件发送失败")
        response = web.to("/dashboard", "mailfail")
        web.set_session(response, sid)
    # **这里不清账**（注册成功不清）：清掉之后，一个 IP 只要每次都注册成功
    # 就能无限注册下去——而「一个小时最多 5 个」正是为了不让一个来源把我们
    # 的发信域名刷成垃圾。`_forget` 是给「试了几次密码终于想起来了」这种
    # 正常失败准备的。
    return response


# ---------------------------------------------------------------- 登录


@router.get("/login")
async def login_page(request: Request):
    """已登录的人不该看到一个登录框——但**那句话要跟着他走**（见上一条）。"""
    from .app import viewer
    who = await viewer(request)
    if who is not None:
        return web.to("/dashboard", request.query_params.get("m"))
    return render(request, "login.html", user=None, here="login")


@router.post("/login")
async def login(request: Request):
    from .app import db
    blocked = _too_fast(request, "login", "/login")
    if blocked is not None:
        return blocked
    form = await request.form()
    if not await _captcha(form, request):
        return web.to("/login", "captcha")
    email = web.field(form, "email").lower()
    password = web.field(form, "password")
    if not email or not password:
        return web.to("/login", "empty")

    at = clock.now()
    agent, ip = web.client_of(request)

    # 撞库的第二道：同一个人换着邮箱试，或者同一个邮箱被换着 IP 试。
    #
    # 键是 **(IP, 邮箱) 这一对**，不是邮箱本身。只按邮箱限的话，
    # 攻击者用一个陌生 IP 把某个邮箱的额度打满，那个真人一小时之内就登不进来
    # ——那是拿我们的限制器把他锁在门外。按这一对限，攻击者只能锁住自己。
    if not limits.limiter.check("login-email", f"{ip}:{email}", at).ok:
        return web.to("/login", "toofast")

    def work(conn):
        user = users.by_email_on(conn, email)
        stored = users.password_of_on(conn, user.user_id) if user else ""
        # **没有这个邮箱时也跑一次哈希比较**，拿一个假哈希当输入。
        # 不跑的话「不存在」会明显更快返回，而那个时间差就是一个
        # 「这个邮箱注册过没有」的查询接口——正是上面那段注释要防的东西。
        ok = users.check_password(password, stored or users.DUMMY_HASH)
        if user is None or not ok:
            users.log_login_on(conn, email, False,
                               "no-user" if user is None else "bad-password",
                               agent, ip, at)
            return None
        if user.status != users.ACTIVE or user.deleted_at:
            users.log_login_on(conn, email, False, "banned", agent, ip, at)
            return None
        users.log_login_on(conn, email, True, "", agent, ip, at)
        return sessions.create_on(conn, user.user_id, agent, ip, at)

    sid = await db.run(work)
    if sid is None:
        return web.to("/login", "bad")
    # 成功才清账：失败要留着（见 `limits.py`）。
    _forget(request, "login")
    limits.limiter.forget("login-email", f"{ip}:{email}")
    response = web.to("/dashboard")
    web.set_session(response, sid)
    return response


@router.post("/logout")
async def logout(request: Request):
    from .app import db, viewer
    who = await viewer(request)
    if who is not None:
        await db.run(lambda c: sessions.revoke_on(c, who.sid, who.user_id,
                                                  clock.now()))
    response = web.to("/", "loggedout")
    web.clear_session(response)
    return response


# ---------------------------------------------------------------- 验证邮箱


@router.get("/verify")
async def verify(request: Request):
    from .app import db
    token = request.query_params.get("t", "")
    if not token:
        return web.to("/dashboard", "badlink")
    def work(conn):
        user_id = tokens.consume_on(conn, token, tokens.VERIFY, clock.now())
        if user_id is not None:
            return user_id, True
        # 见 `tokens.used_verify_for_on`：链接被打开两次（浏览器预取、用户
        # 刷新、邮件客户端扫一遍）时，第二次不该看到「链接无效」。
        already = tokens.used_verify_for_on(conn, token)
        return already, False

    user_id, fresh = await db.run(work)
    if user_id is None:
        return web.to("/dashboard", "badlink")
    await db.run(lambda c: users.mark_verified_on(c, user_id, clock.now()))
    del fresh
    return web.to("/dashboard", "verified")


@router.post("/verify/resend")
async def verify_resend(request: Request):
    from .app import db, must
    who = await must(request)
    if who.verified:
        return web.to("/dashboard")
    blocked = _too_fast(request, "resend", "/dashboard")
    if blocked is not None:
        return blocked
    at = clock.now()
    token = await db.run(lambda c: tokens.issue_on(c, who.user_id, tokens.VERIFY, at))
    try:
        await mail.send_verify(who.email, _links_to(tokens.VERIFY, token))
    except mail.MailError:
        return web.to("/dashboard", "mailfail")
    return web.to("/dashboard", "sent")


# ---------------------------------------------------------------- 找回密码


@router.get("/forgot")
async def forgot_page(request: Request):
    return render(request, "forgot.html", user=None)


@router.post("/forgot")
async def forgot(request: Request):
    from .app import db
    blocked = _too_fast(request, "forgot", "/forgot")
    if blocked is not None:
        return blocked
    form = await request.form()
    if not await _captcha(form, request):
        return web.to("/forgot", "captcha")
    email = web.field(form, "email").lower()
    if not email:
        return web.to("/forgot", "empty")

    at = clock.now()

    def work(conn):
        user = users.by_email_on(conn, email)
        if user is None:
            return None
        return tokens.issue_on(conn, user.user_id, tokens.RESET, at)

    token = await db.run(work)
    # **不管有没有这个用户，说的话都一样。** 见模块文档。
    if token is not None:
        try:
            await mail.send_reset(email, _links_to(tokens.RESET, token))
        except mail.MailError:
            log.warning("重置密码邮件发送失败")
            return web.to("/forgot", "mailfail")
    return web.to("/forgot", "sent")


@router.get("/reset")
async def reset_page(request: Request):
    token = request.query_params.get("t", "")
    if not token:
        return web.to("/forgot", "badlink")
    # 这里**不校验令牌**，让用户先看到表单。校验放在提交时：
    # 现在校验的话，一个过期链接会把他弹回去而他还没来得及明白发生了什么，
    # 而且校验会消耗掉令牌（`consume_on` 是原子的），于是表单提交时它已经没了。
    return render(request, "reset.html", user=None, token=token)


@router.post("/reset")
async def reset(request: Request):
    from .app import db
    form = await request.form()
    token = web.field(form, "token", limit=120)
    password = web.field(form, "password")
    again = web.field(form, "again")

    if not password:
        return web.to(f"/reset?t={token}", "empty")
    if len(password) < MIN_PASSWORD:
        return web.to(f"/reset?t={token}", "short")
    if password != again:
        return web.to(f"/reset?t={token}", "mismatch")

    at = clock.now()
    agent, ip = web.client_of(request)

    def work(conn):
        user_id = tokens.consume_on(conn, token, tokens.RESET, at)
        if user_id is None:
            return None
        users.set_password_on(conn, user_id, password)
        # **改完立刻吊销全部会话。** 如果是别人偷了号，这一下把他踢出去。
        sessions.revoke_all_on(conn, user_id, at, "password-reset")
        # 再给当前浏览器一个新会话：用户刚证明了他能收到这个邮箱的信，
        # 让他重新登录一次没有增加任何安全性，只是多一步。
        return sessions.create_on(conn, user_id, agent, ip, at)

    sid = await db.run(work)
    if sid is None:
        return web.to("/forgot", "badlink")
    response = web.to("/dashboard", "pwchanged")
    web.set_session(response, sid)
    return response


# ---------------------------------------------------------------- 账户设置


@router.get("/account")
async def account(request: Request):
    from .app import db, must
    who = await must(request)
    at = clock.now()

    def work(conn):
        return (users.get_on(conn, who.user_id),
                sessions.devices_of_on(conn, who.user_id, at),
                users.recent_logins_on(conn, who.email),
                deletion.pending_on(conn, who.user_id))

    user, devices, logins, pending_delete = await db.read(work)
    return render(request, "account.html", user=user, here="account",
                  devices=devices, logins=logins, this_sid=who.sid,
                  pending_delete=pending_delete)


@router.post("/account/password")
async def change_password(request: Request):
    from .app import db, must
    who = await must(request)
    form = await request.form()
    current = web.field(form, "current")
    password = web.field(form, "password")
    again = web.field(form, "again")

    if not current or not password:
        return web.to("/account", "empty")
    if len(password) < MIN_PASSWORD:
        return web.to("/account", "short")
    if password != again:
        return web.to("/account", "mismatch")

    at = clock.now()
    agent, ip = web.client_of(request)

    def work(conn):
        if not users.check_password(current, users.password_of_on(conn, who.user_id)):
            return None
        users.set_password_on(conn, who.user_id, password)
        sessions.revoke_all_on(conn, who.user_id, at, "password-change")
        return sessions.create_on(conn, who.user_id, agent, ip, at)

    sid = await db.run(work)
    if sid is None:
        return web.to("/account", "wrongpw")
    response = web.to("/account", "pwchanged")
    web.set_session(response, sid)
    return response


@router.post("/account/devices")
async def kick_devices(request: Request):
    """退出其他设备。

    这是用户唯一能自助止损的手段（「我好像在网吧登过」），
    所以它要在账户页上，而不是藏在客服那边。
    """
    from .app import db, must
    who = await must(request)
    at = clock.now()
    agent, ip = web.client_of(request)

    def work(conn):
        sessions.revoke_all_on(conn, who.user_id, at, "kick-others")
        return sessions.create_on(conn, who.user_id, agent, ip, at)

    sid = await db.run(work)
    response = web.to("/account", "kicked")
    web.set_session(response, sid)
    return response


# ---------------------------------------------------------------- 注销


@router.post("/account/delete")
async def request_deletion(request: Request):
    """提交注销申请：进等待期，并把撤销链接发到邮箱。

    三件事值得写下来：

    **一、要输密码。** 这是一个不可逆动作的第一个动作，而它的守卫只是一个
    已经打开的浏览器。加一次密码，等于要求「此刻坐在键盘前的这个人是本人」。

    **二、要打「注销」两个字，不是一个勾选框。** 勾选可以在没看的情况下点，
    而打字要求先看懂。

    **三、只踢其他设备，当前这台留着。** 和「退出其他设备」同一个形状，理由
    也一样：万一这封申请是别人用偷来的会话提交的，踢干净能让本人马上发现。
    而把当前这台也踢掉，本人在等待期里就看不到任何状态了——他只能靠那封信，
    而那封信可能就在垃圾箱里。

    **账户在等待期里继续能用。** 它是一个还没走的客户，付过钱；等待期是给他
    反悔的，不是惩罚。撤销入口有两个：账户页上的按钮，和信里的链接。
    """
    from .app import db, must
    who = await must(request)
    form = await request.form()
    word = web.field(form, "confirm", limit=20).strip()
    password = web.field(form, "password")

    if word != DELETE_WORD:
        return web.to("/account", "needword")
    if not password:
        return web.to("/account", "empty")
    at = clock.now()
    agent, ip = web.client_of(request)

    def work(conn):
        if not users.check_password(password, users.password_of_on(conn, who.user_id)):
            return None
        # 老代码的公式。**天数从订单算**，不是从权益算——退款过的钱不算。
        wait = deletion.wait_days(deletion.paid_days_on(conn, who.user_id))
        token, due_at = deletion.request_on(conn, who.user_id, at)
        sessions.revoke_all_on(conn, who.user_id, at, "account-deleting")
        return token, due_at, wait, sessions.create_on(conn, who.user_id, agent, ip, at)

    result = await db.run(work)
    if result is None:
        return web.to("/account", "wrongpw")
    token, due_at, wait, sid = result

    response = web.to("/account", "deleted")
    web.set_session(response, sid)
    try:
        await mail.send_delete(
            who.email,
            f"{settings_origin()}/undelete?t={token}",
            _due_text(due_at), wait,
        )
    except mail.MailError:
        # 信没发出去也要如实说。**但申请已经成立了**——撤销在账户页上
        # 也点得到，所以这个用户不会因此被困住。
        log.warning("注销确认邮件发送失败")
        response = web.to("/account", "mailfail")
        web.set_session(response, sid)
    return response


@router.get("/undelete")
async def undelete(request: Request):
    """撤销注销。**不需要登录**——这封信就是凭证。

    一个已经注销成功的人登不进来（账号已经没了），而这封信在等待期结束之后
    再点也没有意义了，两个阶段都是同一句话。
    """
    from .app import db, viewer
    token = request.query_params.get("t", "")
    user_id = await db.run(
        lambda c: deletion.cancel_on(c, token, clock.now()))
    if user_id is None:
        return web.to("/", "gonelink")
    log.info("注销已撤销")
    # 登录着的人回**账户页**（他能在那里看到状态确实回来了）；没登录的回登录页。
    # 一律回登录页的话，登录着的人会先被跳到概览、提示语被丢掉。
    if await viewer(request) is not None:
        return web.to("/account", "undeleted")
    return web.to("/login", "undeleted")


@router.post("/account/delete/cancel")
async def cancel_deletion(request: Request):
    """账户页上那个撤销按钮。走登录态，不需要那封信。"""
    from .app import db, must
    who = await must(request)
    await db.run(lambda c: deletion.cancel_for_user_on(c, who.user_id, clock.now()))
    return web.to("/account", "undeleted")


def settings_origin() -> str:
    from .config import settings
    return settings.public_origin


def _due_text(due_at: int) -> str:
    """到期那天的日期，北京时间。信里写「11 月 5 日」比写「15 天后」有用。"""
    from datetime import datetime
    moment = datetime.fromtimestamp(due_at, clock.BEIJING)
    return f"{moment.year} 年 {moment.month} 月 {moment.day} 日"
