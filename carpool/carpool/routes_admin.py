"""管理后台。

## 谁能进来（2026-10-17 起）

**独立的管理员账号密码**，与乘客账号无关：另一张表（`admins`）、另一族会话
（`admin_sid`）。拿乘客 cookie 的人在后台仍然是未登录；反过来也一样。

在这之前后台复用乘客的邮箱密码登录、靠 `users.is_admin` 一个标记——
用户明确要求改掉。原来的 `is_admin` 列还在库里（存量数据不动），但**它不再是
任何一条路的通行证**：`must_admin` 只认 `admin_sid`。

## 不是管理员的人看到的是 404

不是 403。403 说的是「这里有个东西，只是你没权限」——那对揣着一个普通账号
挨个试路径的人是一份地图。404 说的是「这里什么都没有」。

## 后台里的每一个动作都要写审计

补时、换号、退款、封号、改价、下线号、写公告——`admin.py` 里每个函数都调
`audit.record_on`，而 `actor` 是这里传进去的管理员（`admin:<用户名>`）。
**这是整条链上唯一知道「谁做的」的地方**：数据里看不出是谁按的按钮。

## 表单一律 POST

后台的每个动作都改数据。GET 会被浏览器预取、被「后退」重放、被顺手贴进聊天窗口，
而这些动作里有钱。
"""
from __future__ import annotations

import ipaddress
import json
import logging
import re
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Request

from . import (
    accounts,
    admin,
    admins,
    allocate,
    announcements,
    audit,
    clock,
    health,
    heartbeat,
    import_account,
    limits,
    ops,
    orders,
    requestlog,
    sessions,
    slots,
    users,
    web,
)
from .config import settings
from .render import render

log = logging.getLogger("carpool")
from .csrf import protect

router = APIRouter(dependencies=[Depends(protect)])


# 一级导航的**唯一清单**。加一个后台页面就是加一行 + 一个模板：
# 页面文件不是这张表生成的，但这张表是模板里导航的唯一来源，
# 所以不存在「新页面做了、导航忘了加」——那张页面在后台里等于不存在。
# slug 是模板判 `aria-current` 用的，也就是 `here`。
ADMIN_PAGES = (
    ("admin", "总览", "/admin"),
    ("admin_users", "用户", "/admin/users"),
    ("admin_orders", "订单", "/admin/orders"),
    ("admin_pool", "号池", "/admin/pool"),
    ("admin_health", "健康", "/admin/health"),
    ("admin_egress", "出口", "/admin/egress"),
    ("admin_offers", "商品", "/admin/offers"),
    ("admin_notices", "公告", "/admin/announcements"),
    ("admin_ops", "待办", "/admin/ops"),
    ("admin_audit", "审计", "/admin/audit"),
    ("admin_logs", "日志", "/admin/logs"),
)


async def must_admin(request: Request) -> admins.Admin:
    """管理员，否则 303 去管理员登录页。

    `admin_sid` 认不出来（没登录 / 过期 / 已退出 / 账号被停用）一律是
    **请重新登录**——不区分原因，因为区分开只是告诉试探者哪一步对了。
    """
    from .app import db
    sid = request.cookies.get(admins.COOKIE, "")
    who = await db.run(lambda c: admins.session_resolve_on(c, sid, clock.now())) \
        if sid else None
    if who is None:
        raise HTTPException(status_code=303, headers={"location": "/admin/login"})
    return who


async def _nav_counts(request: Request) -> int:
    """导航上那个「待办」的数字。每一页都要它，所以有一个共用的取法。"""
    from .app import db
    return await db.read(lambda c: len(ops.open_on(c, limit=1000)))


async def _page(request: Request, template: str, who: admins.Admin, **context):
    """渲染一个后台页面。

    `admin` 是**看页面的人**；被看的对象各页自己传（用户页传 `target`）。
    乘客导航不渲染（`user=None`）：后台的顶栏由 `admin_base.html` 覆盖，
    那里只回答「我是谁、怎么退出」，不放一串点了会跳到乘客登录墙的链接。
    """
    context.setdefault("ops_open", await _nav_counts(request))
    context.setdefault("pages", ADMIN_PAGES)
    return render(request, template, user=None, admin=who, **context)


# ---------------------------------------------------------------- 登录

# 失败一律同一句话（`web.SAYS` 里的 `adminbad`）。不区分「没有这个用户名」
# 和「密码不对」——那是一份可以被批量跑出来的管理员名单。
def _admin_signin_failed():
    return web.to("/admin/login", "adminbad")


@router.get("/admin/login")
async def admin_login_page(request: Request):
    """登录框。已登录的人回总览。"""
    from .app import db
    sid = request.cookies.get(admins.COOKIE, "")
    who = await db.run(lambda c: admins.session_resolve_on(c, sid, clock.now())) \
        if sid else None
    if who is not None:
        return web.to("/admin")
    return render(request, "admin_login.html", user=None, here="admin_login")


@router.post("/admin/login")
async def admin_login(request: Request):
    from .app import db
    form = await request.form()
    username = web.field(form, "username", limit=80)
    password = web.field(form, "password", limit=200)

    # **限流在哈希之前。** 一次比对是 10 万轮 pbkdf2；挡在哈希后面等于没挡。
    _, ip = web.client_of(request)
    at = clock.now()
    if not limits.limiter.check("admin-login", ip, at).ok:
        return web.to("/admin/login", "toofast")
    if not username or not password:
        return _admin_signin_failed()
    # 同一个人换着用户名试，或者同一个用户名被换着 IP 试：键是这一对。
    if not limits.limiter.check("admin-login-user", f"{ip}:{username}", at).ok:
        return web.to("/admin/login", "toofast")

    who = await db.run(lambda c: admins.verify_on(c, username, password))
    if who is None:
        log.warning("管理员登录失败 user=%r", username[:40])
        return _admin_signin_failed()

    agent, ip = web.client_of(request)
    sid = await db.run(lambda c: admins.session_create_on(
        c, who.admin_id, agent, ip, clock.now()))
    limits.limiter.forget("admin-login", ip)
    response = web.to("/admin")
    response.set_cookie(
        admins.COOKIE, sid,
        max_age=admins.SESSION_DAYS * clock.DAY, httponly=True,
        secure=settings.secure_cookies, samesite="lax", path="/",
    )
    return response


@router.post("/admin/logout")
async def admin_logout(request: Request):
    from .app import db
    who = await must_admin(request)
    sid = request.cookies.get(admins.COOKIE, "")
    await db.run(lambda c: admins.session_revoke_on(
        c, sid, who.admin_id, clock.now()))
    response = web.to("/admin/login")
    response.delete_cookie(admins.COOKIE, path="/")
    return response


# ---------------------------------------------------------------- 总览


@router.get("/admin")
async def overview(request: Request):
    from .app import db
    who = await must_admin(request)
    at = clock.now()

    def work(conn):
        return admin.overview_on(conn, at), audit.recent_on(conn, limit=15)

    stats, recent = await db.read(work)
    return await _page(request, "admin_overview.html", who, here="admin",
                       stats=stats, recent_audit=recent)


# ---------------------------------------------------------------- 用户


@router.get("/admin/users")
async def user_list(request: Request):
    from .app import db
    who = await must_admin(request)
    q = request.query_params.get("q", "").strip()
    rows = await db.read(lambda c: admin.search_users_on(c, q))
    return await _page(request, "admin_users.html", who, here="admin_users",
                       q=q, rows=rows)


@router.get("/admin/users/{user_id}")
async def user_detail(request: Request, user_id: str):
    from .app import db
    who = await must_admin(request)

    def work(conn):
        return users.get_on(conn, user_id), admin.user_detail_on(conn, user_id)

    target, detail = await db.read(work)
    return await _page(request, "admin_user.html", who, here="admin_users",
                       target=target, detail=detail)


@router.post("/admin/users/{user_id}/ban")
async def user_ban(request: Request, user_id: str):
    from .app import db
    who = await must_admin(request)
    ban = await db.read(
        lambda c: users.get_on(c, user_id).status == users.ACTIVE)
    await db.run(lambda c: admin.ban_on(c, user_id, who.email, banned=ban))
    return web.to(f"/admin/users/{user_id}", "banned" if ban else "unbanned")


@router.post("/admin/users/{user_id}/kick")
async def user_kick(request: Request, user_id: str):
    from .app import db
    who = await must_admin(request)
    await db.run(lambda c: sessions.revoke_all_on(c, user_id, clock.now(),
                                                  "admin-kick"))
    audit_note = f"管理员 {who.email} 踢掉了全部设备"
    await db.run(lambda c: audit.record_on(c, who.email, audit.BAN_USER,
                                           user_id, audit_note))
    return web.to(f"/admin/users/{user_id}", "kicked")


# 「把某个乘客设为管理员」这个按钮没有了。后台权限现在是一张独立的表
# （`admins`），授权走命令行（`python -m carpool.grant_admin`），
# 不走页面——第一批管理员不可能由后台授予，而给一个乘客后台权限
# 现在根本不是一回事（他没有后台的用户名和密码）。


# ---------------------------------------------------------------- 权益


@router.post("/admin/entitlements/{entitlement_id}/compensate")
async def compensate(request: Request, entitlement_id: str):
    from .app import db
    who = await must_admin(request)
    form = await request.form()
    days = web.field(form, "days", limit=4)
    reason = web.field(form, "reason", limit=200)
    owner = await db.read(lambda c: owner_of(c, entitlement_id))
    if not days.isdigit() or not reason:
        # 回**这个人**的页面，不是回订单页：补时的表单在用户页上，
        # 把他扔到别处他就得重新搜一遍自己在看谁。
        return web.to(f"/admin/users/{owner}", "badinput")

    def work(conn):
        admin.compensate_on(conn, entitlement_id, int(days) * clock.DAY, reason,
                            who.email, clock.now())
        return owner_of(conn, entitlement_id)

    return web.to(f"/admin/users/{await db.run(work)}", "compensated")


@router.post("/admin/entitlements/{entitlement_id}/move")
async def move_account(request: Request, entitlement_id: str):
    from .app import db, mirror
    who = await must_admin(request)
    form = await request.form()
    account_id = web.field(form, "account_id", limit=64)
    if not account_id:
        return web.to("/admin/pool", "badinput")

    def work(conn):
        from . import entitlements as ents
        old = admin.move_account_on(conn, entitlement_id, account_id, who.email,
                                    clock.now())
        return old, ents.get_on(conn, entitlement_id).user_id

    old, user_id = await db.run(work)
    # **放座通知要在事务外面发**：一次网络往返，而写事务是串行的。
    # 不发的话，下一个人买进那个号会看到这个人的对话——换号这条路上最严重的后果。
    if old is not None:
        await mirror.released(old.seat, old.account_id)
    return web.to(f"/admin/users/{user_id}", "moved")


def owner_of(conn, entitlement_id: str) -> str:
    """这张权益是谁的。补时/换号之后要跳回那个人的页面。"""
    from . import entitlements as ents
    return ents.get_on(conn, entitlement_id).user_id


# ---------------------------------------------------------------- 订单


@router.get("/admin/orders")
async def order_list(request: Request):
    from .app import db
    who = await must_admin(request)
    q = request.query_params.get("q", "").strip()
    status = request.query_params.get("status", "").strip()
    rows = await db.read(lambda c: admin.search_orders_on(c, q, status))
    return await _page(request, "admin_orders.html", who, here="admin_orders",
                       q=q, status=status, rows=rows)


@router.get("/admin/orders/{order_id}")
async def order_detail(request: Request, order_id: str):
    from .app import db
    who = await must_admin(request)

    def work(conn):
        return (orders.get_on(conn, order_id),
                audit.for_target_on(conn, order_id))

    order, trail = await db.read(work)
    return await _page(request, "admin_order.html", who, here="admin_orders",
                       order=order, order_audit=trail)


@router.post("/admin/orders/{order_id}/refund-claim")
async def refund_claim(request: Request, order_id: str):
    """标记「退款处理中」。

    判据里用户要在订单上看到「退款中」。钱是在渠道后台手动退的，所以从答应
    到钱出去有一段时间——这段时间页面上原来一个字都没有。

    **不动账**（不重算、不放座、不得到期时间）：钱还在，权益就该照常到
    原来的日子。理由写在 `orders.claim_refund_on` 和迁移 0009 里。
    """
    from .app import db
    who = await must_admin(request)
    form = await request.form()
    reason = web.field(form, "reason", limit=200)
    if not reason:
        return web.to(f"/admin/orders/{order_id}", "badinput")

    def work(conn):
        order = orders.claim_refund_on(conn, order_id, clock.now())
        audit.record_on(conn, who.email, audit.REFUND_CLAIM, order_id,
                        f"{order.amount_minor} 分：{reason}", clock.now())
        return order

    await db.run(work)
    return web.to(f"/admin/orders/{order_id}", "refundclaimed")


@router.post("/admin/orders/{order_id}/refund-unclaim")
async def refund_unclaim(request: Request, order_id: str):
    """撤销「退款处理中」的标记（退款没谈成，或者点错了）。

    没有这一条，一次误点会让用户的订单页永远停在「退款处理中」。
    """
    from .app import db
    who = await must_admin(request)

    def work(conn):
        order = orders.unclaim_refund_on(conn, order_id)
        audit.record_on(conn, who.email, audit.REFUND_UNCLAIM, order_id,
                        f"{order.amount_minor} 分", clock.now())
        return order

    await db.run(work)
    return web.to(f"/admin/orders/{order_id}", "refundunclaimed")


@router.post("/admin/orders/{order_id}/refund")
async def refund(request: Request, order_id: str):
    """例外退款：只限重复扣款 / 误扣 / 无法交付（PRD 09 Q81）。

    **钱不在这里退**——自动退款要渠道的退款权限，而这一期没有。
    这里做的是记账：`refunded_at` 一写上，重算就跳过这笔，退干净之后
    席位立刻放回池子（同车其他人不受影响）。

    所以按钮下面必须写清「钱要在渠道后台手动退」，否则运营会以为点完就完了。
    """
    from .app import db, mirror
    who = await must_admin(request)
    form = await request.form()
    reason = web.field(form, "reason", limit=200)
    if not reason:
        return web.to(f"/admin/orders/{order_id}", "badinput")

    def work(conn):
        order, released = orders.refund_on(conn, order_id, clock.now())
        audit.record_on(conn, who.email, audit.REFUND, order_id,
                        f"{order.amount_minor} 分：{reason}", clock.now())
        if order.entitlement_id:
            from . import entitlements as ents
            return order.user_id, released, ents.get_on(conn, order.entitlement_id).user_id
        return None, released, None

    _, released, user_id = await db.run(work)
    if released is not None:
        await mirror.released(released.seat, released.account_id)
    return web.to(f"/admin/orders/{order_id}", "refunded")


@router.post("/admin/orders/{order_id}/settlement-refund")
async def settlement_refund(request: Request, order_id: str):
    from .app import db
    who = await must_admin(request)
    form = await request.form()
    try:
        amount = int(web.field(form, "amount_minor", limit=20))
    except ValueError:
        return web.to(f"/admin/orders/{order_id}", "badinput")
    await db.run(lambda c: orders.complete_settlement_on(c, order_id, amount, who.email, clock.now()))
    return web.to(f"/admin/orders/{order_id}", "refunded")


@router.post("/admin/orders/{order_id}/mark-paid")
async def mark_paid(request: Request, order_id: str):
    """补单：**已经确认钱到了**，但回调没到（或者关单之后才到而当时没位子）。

    流水号写成 `manual-…`，对账时一眼看得出这是人工介入的。

    没有空位时会 `SoldOut`：那说明这笔钱确实到账了而我们现在给不了东西，
    所以要留在待办里等人处理，而不是静默失败。所以这里**先记待办再抛**。
    """
    from .app import db
    who = await must_admin(request)
    form = await request.form()
    reason = web.field(form, "reason", limit=200)
    if not reason:
        return web.to(f"/admin/orders/{order_id}", "badinput")

    def work(conn):
        try:
            order = admin.mark_paid_on(conn, order_id, who.email, clock.now())
        except allocate.SoldOut as exc:
            # 到这里说明钱确实到了而我们给不了东西——留在待办里等人处理，
            # 而不是静默失败。**注意这个待办是在同一个事务里写的**，
            # 而 `pay_on` 已经把事务回滚了（异常穿过了它），所以这里写的
            # 那一行是干净的。
            ops.enqueue_on(conn, ops.LATE_PAYMENT_NO_SEAT, order_id,
                           f"补单时没有空位：{exc}", clock.now())
            return None
        del order
        return True

    paid = await db.run(work)
    if paid is None:
        return web.to(f"/admin/orders/{order_id}", "noseat")
    return web.to(f"/admin/orders/{order_id}", "markedpaid")


# ---------------------------------------------------------------- 号池

# 配置卡上一个字段的说法。用来把「哪个框错了」说成人话——错误提示只带字段名，
# 不带任何值和任何凭据。
_CRED_LABEL = {
    "account_id": "账号 ID",
    "session_token_v2": "ST（会话令牌）",
    "user_agent": "UA",
    "jar": "cookiejar",
    "tier": "档位",
    "proxy": "代理链接",
    "slot_id": "槽位 ID",
    "slot_webchat": "webchat 地址",
    "slot_webchat_id": "webchat 槽位名",
    "codex_rt": "Codex RT",
}
_CRED_WHY = {
    "account_id": "账号 ID 必须是上游的 id（字母、数字和连字符），不能为空。",
    "session_token_v2": "ST 不能为空。",
    "user_agent": "UA 不能为空——空 UA 会被上游当机器人，镜像和体检会得出相反的结论。",
    "jar": "cookiejar 必须是 JSON 对象，比如 {\"a\": \"b\"}；留空表示没有。",
    "tier": "档位只能是 free / plus / pro。",
    "proxy": "代理必须是 socks5://host:port 或 http://host:port；留空表示不改。",
    "slot_id": "槽位 ID 是字母、数字、下划线或连字符。",
    "slot_webchat": "webchat 地址要带 http://，例如 http://127.0.0.1:8792。",
    "slot_webchat_id": "webchat 槽位名是那台 VM 里 webchat 服务的槽位 id。",
    "codex_rt": "Codex RT 是一段文本；它只进库，不进审计和日志。",
}
_ACCOUNT_ID = re.compile(r"^[A-Za-z0-9_-]{8,80}$")
_PROXY_SCHEMES = ("socks5", "socks5h", "http", "https")


class _CredError(Exception):
    """配置卡上某一个框不合格。`field` 决定哪个框被标红。"""

    def __init__(self, field: str):
        self.field = field
        super().__init__(field)


def _proxy_ok(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme in _PROXY_SCHEMES and bool(parts.hostname) and \
        parts.port is not None


def _apply_credential(conn, form, account_id: str, actor: str, at: int):
    """把配置卡的表单落到库：校验 → 出口 → 凭据新版本 → 审计。

    **单条编辑和新增走同一个函数。** 两份校验迟早会长歪，而凭据这一环
    长歪的代价是这个号看起来配好了、实际不能用。
    """
    token = web.field(form, "session_token_v2", limit=20000)
    if not token:
        raise _CredError("session_token_v2")
    ua = web.field(form, "user_agent", limit=400)
    if not ua:
        raise _CredError("user_agent")

    jar: dict[str, str] = {}
    raw_jar = web.field(form, "jar", limit=8000)
    if raw_jar:
        try:
            loaded = json.loads(raw_jar)
        except ValueError:
            raise _CredError("jar") from None
        if not isinstance(loaded, dict):
            raise _CredError("jar")
        jar = {str(k): str(v) for k, v in loaded.items()}

    tier = web.field(form, "tier", limit=10).lower()
    if tier and tier not in ("free", "plus", "pro"):
        raise _CredError("tier")

    proxy = web.field(form, "proxy", limit=300)
    if proxy and not _proxy_ok(proxy):
        raise _CredError("proxy")

    try:
        existing = accounts.get_on(conn, account_id)
    except KeyError:
        existing = None

    tier = tier or (existing["tier"] if existing is not None else "plus")
    if existing is None:
        purpose = "free" if tier == "free" else "paid"
    else:
        # 档位改了就跟着改用途；免费号升成付费档时用途回到 paid。
        purpose = "free" if tier == "free" else (
            "paid" if existing["purpose"] == "free" else existing["purpose"])
    # 代理框留空 = 不改（凭据不回显，所以不能要求运营每次重贴代理）。
    # 要把一个号改成直连，用下面那个「改出口」的下拉。
    egress_id = (existing["egress_id"] or "") if existing is not None else ""
    if proxy:
        egress_id = admin.egress_for_url_on(conn, proxy, actor, at)

    record = {
        "account_id": account_id,
        "session_token_v2": token,
        "access_token": web.field(form, "access_token", limit=8000),
        "jar": jar,
        "user_agent": ua,
        "originator": web.field(form, "originator", limit=100),
    }
    version = import_account.put_record(
        conn, record, tier=tier, purpose=purpose, egress=egress_id,
        # 表单里没有指纹框：**这里不覆盖它**。`put_record` 会把指纹写成传进来的值，
        # 传空等于每次保存凭据都把这个号的指纹抹掉。
        fingerprint=existing["fingerprint"] if existing is not None else "")

    if existing is not None and existing["status"] != "active":
        # 保存凭据不悄悄把一个停用的号改回在用。命令行导入的「导入即启用」
        # 是给「这个号死了、我重新采了一份」那条路用的；后台这张卡是配置，
        # 启用是一个单独的、有意的动作（上面那三个状态按钮）。
        conn.execute("UPDATE accounts SET status=? WHERE account_id=?",
                     (existing["status"], account_id))

    audit.record_on(conn, actor, audit.ACCOUNT_IMPORT, account_id,
                    f"凭据 v{version}；出口 {egress_id or '直连'}", at)
    return version


def _cred_back(account_id: str, field: str = ""):
    """配置失败：回到号池页，告诉它是哪个号、哪个框。"""
    path = f"/admin/pool?acc={quote(account_id)}"
    if field:
        path += f"&f={field}"
    return web.to(path, "badinput")


def _retired_back(account_id: str = ""):
    """The legacy credential form is retired, not the value that was typed.

    Reporting it as a field error taught operators to retype a UA they did not
    get wrong. Say what happened and where the supported path is.
    """
    path = f"/admin/pool?acc={quote(account_id or '')}&legacy=1"
    return web.to(path)


@router.get("/admin/pool")
async def pool(request: Request):
    from .app import db
    who = await must_admin(request)

    field = request.query_params.get("f", "")
    cred_error = None
    if field:
        cred_error = {
            "field": field,
            "label": _CRED_LABEL.get(field, field),
            "account": request.query_params.get("acc", ""),
            "why": _CRED_WHY.get(field, ""),
        }
    retired = request.query_params.get("legacy") == "1"

    def work(conn):
        return admin.pool_rows_on(conn), admin.egress_rows_on(conn)

    rows, egresses = await db.read(work)
    return await _page(request, "admin_pool.html", who, here="admin_pool",
                       rows=rows, egresses=[r["egress"] for r in egresses],
                       cred_error=cred_error, retired=retired)


@router.post("/admin/pool")
async def pool_create(request: Request):
    """新增一个号（配置卡的新增那一份）。"""
    from .app import db
    who = await must_admin(request)
    form = await request.form()
    account_id = web.field(form, "account_id", limit=80)
    if not _ACCOUNT_ID.match(account_id):
        return _cred_back(account_id or "（空）", "account_id")
    at = clock.now()
    try:
        await db.run(lambda c: _apply_credential(c, form, account_id, who.email, at))
    except _CredError as exc:
        return _cred_back(account_id, exc.field)
    except import_account.LegacyImportRetired:
        return _retired_back(account_id)
    except import_account.CredentialRejected:
        return _cred_back(account_id, "user_agent")
    return web.to("/admin/pool", "ok")


@router.post("/admin/pool/{account_id}/credentials")
async def pool_credentials(request: Request, account_id: str):
    """配置卡的保存：ST / 访问令牌 / UA / cookiejar / 档位 / 代理。"""
    from .app import db
    who = await must_admin(request)
    form = await request.form()
    at = clock.now()
    try:
        await db.run(lambda c: _apply_credential(c, form, account_id, who.email, at))
    except _CredError as exc:
        return _cred_back(account_id, exc.field)
    except KeyError:
        return web.to("/admin/pool", "badinput")
    except import_account.LegacyImportRetired:
        return _retired_back(account_id)
    except import_account.CredentialRejected:
        return _cred_back(account_id, "user_agent")
    return web.to("/admin/pool", "ok")


@router.post("/admin/pool/{account_id}/state")
async def pool_state(request: Request, account_id: str):
    from .app import db
    who = await must_admin(request)
    form = await request.form()
    state = web.field(form, "state", limit=10)
    try:
        await db.run(lambda c: admin.set_account_state_on(
            c, account_id, state, who.email, clock.now()))
    except ValueError:
        return web.to("/admin/pool", "badinput")
    return web.to("/admin/pool", "ok")


@router.post("/admin/pool/{account_id}/egress")
async def pool_egress(request: Request, account_id: str):
    from .app import db
    who = await must_admin(request)
    form = await request.form()
    egress_id = web.field(form, "egress_id", limit=64)
    await db.run(lambda c: admin.set_account_egress_on(
        c, account_id, egress_id, who.email, clock.now()))
    return web.to("/admin/pool", "ok")


@router.post("/admin/pool/{account_id}/slot")
async def pool_slot(request: Request, account_id: str):
    """绑定/更新这个号的槽位。

    **这个动作本身不会产生凭据**：只写库并排一个导出作业，由宿主侧 worker
    去调 webchat（它在宿主回环上，业务站容器够不到）。运营看到的是作业状态，
    而不是一个同步等待的按钮。
    """
    from .app import db
    who = await must_admin(request)
    form = await request.form()
    slot_id = web.field(form, "slot_id", limit=64)
    at = clock.now()
    if not slot_id:
        await db.run(lambda c: slots.clear_slot_on(c, account_id, who.email, at))
        return web.to("/admin/pool", "ok")
    webchat = web.field(form, "slot_webchat", limit=200)
    webchat_id = web.field(form, "slot_webchat_id", limit=64)
    rt = web.field(form, "codex_rt", limit=8000)
    try:
        await db.run(lambda c: slots.set_slot_on(
            c, account_id, slot_id, webchat, webchat_id, rt, who.email, at))
    except KeyError:
        return web.to("/admin/pool", "badinput")
    except ValueError as exc:
        return _cred_back(account_id, str(exc))
    return web.to("/admin/pool", "ok")


@router.post("/admin/pool/{account_id}/export")
async def pool_export(request: Request, account_id: str):
    """手动导出一版会话（后台点一下）。"""
    from .app import db
    who = await must_admin(request)
    row = await db.read(lambda c: c.execute(
        "SELECT slot_id FROM accounts WHERE account_id=?", (account_id,)).fetchone())
    if row is None or not row["slot_id"]:
        return _cred_back(account_id, "slot_id")

    def work(conn):
        slots.enqueue_on(conn, account_id, slots.EXPORT, "后台手动导出", clock.now())
        audit.record_on(conn, who.email, audit.SLOT_EXPORT, account_id,
                        "手动导出一版槽位会话", clock.now())

    await db.run(work)
    return web.to("/admin/pool", "ok")


# ---------------------------------------------------------------- 健康


@router.get("/admin/health")
async def health_page(request: Request):
    """号池健康：一眼看出谁不正常、以及该怎么办。

    **没测过的号显示成「还没检查过」，不是绿色。** 一页全绿而其中一半
    根本没测过，是比红色更糟的仪表——它会让人停止检查。
    """
    from .app import db
    who = await must_admin(request)
    wanted = request.query_params.get("s", "")

    def work(conn):
        return (health.rows_on(conn), health.counts_on(conn),
                heartbeat.last_on(conn, heartbeat.HEALTH))

    rows, counts, beat = await db.read(work)
    now = clock.now()
    for row in rows:
        row["shown"] = health.state_of(row, now)
        row["label"] = health.LABEL.get(row["shown"], row["shown"])
        row["tone"] = health.tone(row["shown"])
        row["advice"] = health.ADVICE.get(row["shown"], "")
    # `stale` 是**读的时候**算出来的（见 `health.state_of`），所以筛选要在
    # 算完之后做：按库里的 state 筛会把「检查过期」漏掉。
    shown_counts: dict[str, int] = {}
    for row in rows:
        shown_counts[row["shown"]] = shown_counts.get(row["shown"], 0) + 1
    # 坏的排在最上面：这一页的用法是「有没有要处理的」，而不是按号读一遍。
    rank = {"bad": 0, "warn": 1, "": 2, "good": 3}
    rows.sort(key=lambda r: (rank.get(r["tone"], 2), r["account_id"]))
    if wanted:
        rows = [row for row in rows if row["shown"] == wanted]
    # 计数栏：顺序跟着严重程度走，颜色用和表格同一套 `health.tone`。
    chips = [
        {"state": state, "count": count,
         "label": health.LABEL.get(state, state), "tone": health.tone(state)}
        for state, count in sorted(
            shown_counts.items(), key=lambda kv: (rank.get(health.tone(kv[0]), 2), kv[0]))
    ]
    return await _page(request, "admin_health.html", who, here="admin_health",
                       rows=rows, chips=chips, beat=beat, wanted=wanted)


@router.get("/admin/health/{account_id}")
async def health_detail(request: Request, account_id: str):
    from .app import db
    who = await must_admin(request)

    def work(conn):
        row = next((r for r in health.rows_on(conn)
                    if r["account_id"] == account_id), None)
        return row, health.events_on(conn, account_id)

    row, events = await db.read(work)
    if row is None:
        return web.to("/admin/health")
    now = clock.now()
    row["shown"] = health.state_of(row, now)
    row["label"] = health.LABEL.get(row["shown"], row["shown"])
    row["tone"] = health.tone(row["shown"])
    row["advice"] = health.ADVICE.get(row["shown"], "")
    return await _page(request, "admin_health_detail.html", who,
                       here="admin_health", row=row, events=events)


@router.post("/admin/health/{account_id}/probe")
async def health_probe(request: Request, account_id: str):
    """「现在探一次」。

    **入队，不同步跑。** 一次探活最长 40 秒；挂在一个 HTTP 请求里等它，
    运营会以为页面卡了，再点两下，而那两下会变成两轮探活。
    调度器一分钟一轮，下一轮就会带上它（见 `app.request_health_probe`）。
    """
    from .app import db, request_health_probe
    who = await must_admin(request)
    row = await db.read(lambda c: c.execute(
        "SELECT status FROM accounts WHERE account_id=?", (account_id,)).fetchone())
    if row is None or row["status"] != "active":
        # 停用的号探出来只会是 absent（镜像不答停用号），没有信息量。
        return web.to("/admin/health", "badinput")
    request_health_probe(account_id)
    await db.run(lambda c: audit.record_on(
        c, who.email, audit.HEALTH_PROBE, account_id, "手动触发一次探活",
        clock.now()))
    return web.to(f"/admin/health/{account_id}", "ok")


# ---------------------------------------------------------------- 出口


@router.get("/admin/egress")
async def egress_list(request: Request):
    from .app import db
    who = await must_admin(request)
    rows = await db.read(admin.egress_rows_on)
    return await _page(request, "admin_egress.html", who, here="admin_egress",
                       rows=rows)


@router.post("/admin/egress")
async def egress_add(request: Request):
    from .app import db
    who = await must_admin(request)
    form = await request.form()
    url = web.field(form, "url", limit=200)
    label = web.field(form, "label", limit=80)
    raw_max = web.field(form, "max_accounts", limit=3)
    if not url:
        return web.to("/admin/egress", "badinput")
    await db.run(lambda c: admin.add_egress_on(
        c, url, label, int(raw_max) if raw_max.isdigit() else 3,
        who.email, clock.now()))
    return web.to("/admin/egress", "ok")


@router.post("/admin/egress/{egress_id}/state")
async def egress_state(request: Request, egress_id: str):
    from .app import db
    who = await must_admin(request)
    form = await request.form()
    state = web.field(form, "state", limit=10)
    try:
        await db.run(lambda c: admin.set_egress_state_on(
            c, egress_id, state, who.email, clock.now()))
    except ValueError:
        return web.to("/admin/egress", "badinput")
    return web.to("/admin/egress", "ok")


@router.post("/admin/egress/{egress_id}/geo")
async def egress_geo(request: Request, egress_id: str):
    """人工修正出口的 IP/时区。身份锚点固化后不会自动变（见 docs/V3-IDENTITY）。"""
    from .app import db
    who = await must_admin(request)
    form = await request.form()
    exit_ip = web.field(form, "exit_ip", limit=64)
    timezone = web.field(form, "timezone", limit=64)
    if exit_ip:
        try:
            ipaddress.ip_address(exit_ip)
        except ValueError:
            return web.to("/admin/egress", "badinput")
    if timezone:
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            return web.to("/admin/egress", "badinput")
    await db.run(lambda c: admin.set_egress_geo_on(
        c, egress_id, exit_ip, timezone, who.email, clock.now()))
    return web.to("/admin/egress", "ok")


# ---------------------------------------------------------------- 商品


@router.get("/admin/offers")
async def offer_list(request: Request):
    from .app import db
    who = await must_admin(request)
    rows = await db.read(admin.offers_on)
    return await _page(request, "admin_offers.html", who, here="admin_offers",
                       rows=rows)


@router.post("/admin/offers/{offer_id}")
async def offer_edit(request: Request, offer_id: str):
    """改价或上下架。表单里给哪个字段就改哪个。"""
    from .app import db
    who = await must_admin(request)
    form = await request.form()
    yuan = web.field(form, "yuan", limit=12)
    listed = web.field(form, "listed", limit=2)

    price_minor = None
    if yuan:
        try:
            # 元 → 分。**四舍五入到分**，不是截断：31.005 元这种输入
            # 截断会少收钱，而少收是永远发现的（没有人会去核对一分钱）。
            price_minor = int(round(float(yuan) * 100))
        except ValueError:
            return web.to("/admin/offers", "badinput")
    if price_minor is None and not listed:
        return web.to("/admin/offers", "badinput")

    def work(conn):
        try:
            admin.set_offer_on(conn, offer_id, who.email, price_minor,
                               None if not listed else listed == "1", clock.now())
        except (ValueError, TypeError):
            return False
        return True

    if not await db.run(work):
        return web.to("/admin/offers", "badinput")
    return web.to("/admin/offers", "ok")


# ---------------------------------------------------------------- 公告


@router.get("/admin/announcements")
async def notice_list(request: Request):
    from .app import db
    who = await must_admin(request)
    rows = await db.read(lambda c: c.execute(
        "SELECT * FROM announcements ORDER BY created_at DESC LIMIT 50").fetchall())
    return await _page(request, "admin_announcements.html", who,
                       here="admin_notices", rows=rows)


@router.post("/admin/announcements")
async def notice_write(request: Request):
    """写一条。**存草稿和发布是两个按钮**：公告会出现在所有人的概览页上，
    那一步不该和「我先存一下」共用一个动作。"""
    from .app import db
    who = await must_admin(request)
    form = await request.form()
    title = web.field(form, "title", limit=120)
    body = web.field(form, "body", limit=4000)
    state = web.field(form, "state", limit=12)
    if not title or not body:
        return web.to("/admin/announcements", "badinput")
    if state not in (announcements.DRAFT, announcements.PUBLISHED):
        return web.to("/admin/announcements", "badinput")
    pinned = bool(web.field(form, "pinned", limit=2))
    banner = bool(web.field(form, "banner", limit=2))
    at = clock.now()
    announcement_id = _new_announcement_id()

    def work(conn):
        announcements.write_on(conn, announcement_id, title, body, pinned=pinned,
                               banner=banner, state=state, at=at)
        audit.record_on(conn, who.email, audit.ANNOUNCE_WRITE, announcement_id,
                        f"{state}：{title[:60]}", at)

    await db.run(work)
    return web.to("/admin/announcements", "ok")


@router.post("/admin/announcements/{announcement_id}/withdraw")
async def notice_withdraw(request: Request, announcement_id: str):
    from .app import db
    who = await must_admin(request)
    at = clock.now()

    def work(conn):
        conn.execute("UPDATE announcements SET state='withdrawn', withdrawn_at=?"
                     " WHERE announcement_id=?", (at, announcement_id))
        audit.record_on(conn, who.email, audit.ANNOUNCE_WRITE, announcement_id,
                        "撤回", at)

    await db.run(work)
    return web.to("/admin/announcements", "ok")


def _new_announcement_id() -> str:
    from . import ids
    return ids.announcement()


# ---------------------------------------------------------------- 待办


@router.get("/admin/ops")
async def ops_list(request: Request):
    from .app import db
    who = await must_admin(request)

    def work(conn):
        rows = ops.open_on(conn)
        return [{"entry": row, "label": admin.queue_kind_label(str(row["kind"]))}
                for row in rows]

    rows = await db.read(work)
    return await _page(request, "admin_ops.html", who, here="admin_ops", rows=rows)


@router.post("/admin/ops/{entry_id}/close")
async def ops_close(request: Request, entry_id: str):
    from .app import db
    who = await must_admin(request)
    form = await request.form()
    state = web.field(form, "state", limit=10)
    if state not in ("done", "ignored"):
        state = "done"
    at = clock.now()

    def work(conn):
        ops.close_on(conn, int(entry_id), who.email, state, at)
        audit.record_on(conn, who.email, audit.OPS_CLOSE, entry_id, state, at)

    await db.run(work)
    return web.to("/admin/ops", "ok")


# ---------------------------------------------------------------- 审计与日志


@router.get("/admin/audit")
async def audit_list(request: Request):
    from .app import db
    who = await must_admin(request)
    action = request.query_params.get("action", "").strip()
    rows = await db.read(lambda c: audit.recent_on(c, limit=200, action=action))
    return await _page(request, "admin_audit.html", who, here="admin_audit",
                       rows=rows, action=action)


@router.get("/admin/logs")
async def log_list(request: Request):
    from .app import db
    who = await must_admin(request)
    q = request.query_params.get("q", "").strip()
    only = request.query_params.get("only", "").strip()

    def work(conn):
        if only == "fail":
            return requestlog.failures_on(conn, limit=200)
        return requestlog.search_on(conn, q)

    rows = await db.read(work)
    return await _page(request, "admin_logs.html", who, here="admin_logs",
                       rows=rows, q=q)
