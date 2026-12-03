"""账户页、我的订单、使用记录、福利中心、注销。

这一层只负责把用户自己的东西摆出来。三件事在这里定死：

* **注销要重新输密码**（PRD 第 79 题：敏感操作要重新证明是本人）；
* **注销页写清两条后果**（PRD Q66）：未到期的付费时长不退款、历史对话在上游
  账号上本站删不掉；
* **使用记录只给三样**（PRD Q64）：体验次数明细、深度研究额度、最近失败。
  排障用的内部状态不在这里出现。

注销后的撤销链接要发信，走的是 `mailer.send` 这个公开入口——`mailer` 模块里
只有「验证邮箱」和「重置密码」两个专用函数，而 PRD 07 明确撤销链接属于允许
发出的第三类信，所以这里直接用通用入口，不改别人写好的模块。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse

from chatshare import clock, config, ids
from chatshare.commerce import benefits, credits, entitlements
from chatshare.errors import ChatShareError, Conflict, Denied, NotFound
from chatshare.site import auth, mailer, passwords, session
from chatshare.site.deps import DbDep, UserDep
from chatshare.site.templates import render

router = APIRouter()

# 注销撤销链接的有效期。和重置信一样短：它能把一个正在注销的账号拉回来。
CANCEL_TTL = 24 * 3600

# 注销确认词。打错字不至于把账号注销掉——这是这个页面唯一不可逆的操作。
DELETE_WORD = "注销账号"

LOGIN_TRAIL = 10

# 体验次数的来源，翻成人话。
SOURCE_LABELS = {
    credits.SIGNUP: "新用户赠送",
    credits.CHECKIN: "签到",
    credits.PROMO: "活动码",
    credits.REFERRAL: "好友邀请",
    credits.MIGRATE: "迁移补发",
    credits.USE: "生成消耗",
}


async def _checkin_dot(db, user_id: str, now: int) -> bool:
    state = await benefits.checkin_state(db, user_id, now=now)
    return not state.already and state.count < benefits.CHECKIN_LIMIT


def _invite_link(user_id: str) -> str:
    """邀请链接。

    邀请码就是 `user_id`：它稳定、随机、不随邮箱变化，本来就不对外暴露别的用途，
    再单独造一套邀请码等于多一张表、多一处会不一致的地方。
    """
    return f"{config.settings.site_origin}/register?ref={user_id}"


# ---------------------------------------------------------------- 账户页


async def _account_view(db, user_id: str, email: str, now: int) -> dict:
    def job(conn: sqlite3.Connection) -> dict:
        devices = list(conn.execute(
            """SELECT sid, user_agent, created_at, last_seen FROM user_sessions
                WHERE user_id=? AND revoked_at IS NULL AND expires_at > ?
                ORDER BY last_seen DESC LIMIT 20""",
            (user_id, now)))
        trail = list(conn.execute(
            """SELECT ok, reason, user_agent, at FROM login_events
                WHERE email=? ORDER BY at DESC, id DESC LIMIT ?""",
            (email, LOGIN_TRAIL)))
        referrals = list(conn.execute(
            "SELECT state, created_at, activated_at, paid_at FROM referrals"
            " WHERE inviter_id=? ORDER BY created_at DESC", (user_id,)))
        codes = list(conn.execute(
            "SELECT code, at FROM promo_redemptions WHERE user_id=? ORDER BY at DESC",
            (user_id,)))
        return {"devices": devices, "trail": trail, "referrals": referrals,
                "codes": codes}

    return await db.run_read(job)


@router.get("/account")
async def account(request: Request, db: DbDep, user: UserDep,
                  saved: str = "", error: str = ""):
    now = clock.now()
    view = await _account_view(db, user.user_id, user.email, now)
    return render(request, "account.html", user=user, now=now, saved=saved, error=error,
                  invite=_invite_link(user.user_id), delete_word=DELETE_WORD,
                  benefit_dot=await _checkin_dot(db, user.user_id, now), **view)


@router.post("/account/password")
async def change_password(request: Request, db: DbDep, user: UserDep,
                          old_password: str = Form(""), password: str = Form("")):
    try:
        await auth.change_password(db, user.user_id, old_password, password)
    except ChatShareError as exc:
        view = await _account_view(db, user.user_id, user.email, clock.now())
        return render(request, "account.html", status_code=400, user=user, saved="",
                      error=str(exc),
                      invite=_invite_link(user.user_id), delete_word=DELETE_WORD,
                      **view)

    # 改密码会把全部会话下线，包括当前这一个。不主动清 cookie 的话，用户会
    # 带着一个已经失效的编号继续浏览，每个页面都跳登录页而不知道发生了什么。
    response = RedirectResponse("/login?reset=1", status_code=303)
    response.delete_cookie(session.COOKIE_NAME, path="/")
    return response


@router.post("/account/promo")
async def redeem_code(db: DbDep, user: UserDep, code: str = Form("")):
    now = clock.now()
    try:
        result = await benefits.redeem(db, user.user_id, code.strip(), now=now)
    except ChatShareError as exc:
        return RedirectResponse(f"/benefits?error={exc}", status_code=303)
    if result.already:
        return RedirectResponse("/benefits?error=这个活动码你已经用过了", status_code=303)
    return RedirectResponse(f"/benefits?granted={result.granted}", status_code=303)


@router.post("/account/sessions/revoke")
async def revoke_device(db: DbDep, user: UserDep, sid: str = Form("")):
    if sid:
        # 带上 user_id：只能下线自己的会话。会话编号是客户端传上来的。
        await session.revoke(db, sid, "user_revoked", user_id=user.user_id)
    if sid and sid == user.sid:
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(session.COOKIE_NAME, path="/")
        return response
    return RedirectResponse("/account?saved=device", status_code=303)


# ---------------------------------------------------------------- 我的订单


@router.get("/orders")
async def order_list(request: Request, db: DbDep, user: UserDep, focus: str = ""):
    """我的订单。按时间倒序，每条给商品、金额、状态、有效期、订单号（PRD Q63）。

    `?focus=<订单号>` 是收银台回来时带的（`routes_pay` 的 `/pay/return`），
    用来把刚付款的那一笔标出来。订单状态一律以回调为准，这里一个字段都不改。
    """
    def job(conn: sqlite3.Connection) -> list[dict]:
        out = []
        for row in conn.execute(
            """SELECT o.*, e.ends_at AS entitlement_ends
                 FROM orders o
                 LEFT JOIN entitlements e ON e.entitlement_id = o.entitlement_id
                WHERE o.user_id=? ORDER BY o.created_at DESC, o.order_id""",
            (user.user_id,)):
            out.append({
                "order_id": str(row["order_id"]),
                "tier": str(row["tier"]),
                "vehicle": int(row["vehicle"]),
                "days": int(row["days"]),
                "amount_minor": int(row["amount_minor"]),
                "status": str(row["status"]),
                "kind": str(row["kind"]),
                "created_at": int(row["created_at"]),
                "paid_at": row["paid_at"],
                "entitlement_ends": row["entitlement_ends"],
                "focused": str(row["order_id"]) == focus,
            })
        return out

    rows = await db.run_read(job)
    # PRD 03 的「购买成功」反馈：付款到账就直说「已开通」，别让用户自己去找。
    just_paid = any(r["focused"] and r["status"] == "paid" for r in rows)
    return render(request, "orders.html", user=user, now=clock.now(),
                  orders=rows, just_paid=just_paid)


# ---------------------------------------------------------------- 使用记录


@dataclass(frozen=True)
class Movement:
    label: str
    amount: int
    at: int
    expires_at: int
    request_id: str


@router.get("/usage")
async def usage(request: Request, db: DbDep, user: UserDep):
    """使用记录。只给三样：体验次数明细、深度研究额度、最近失败（PRD Q64）。"""
    now = clock.now()

    def job(conn: sqlite3.Connection) -> dict:
        movements = [
            Movement(SOURCE_LABELS.get(str(r["source"]), str(r["source"])),
                     int(r["amount"]), int(r["at"]), int(r["expires_at"]),
                     # 消耗行的 ref 就是那一次发送的编号，报障时用它定位。
                     str(r["ref"]) if str(r["source"]) == credits.USE else "")
            for r in conn.execute(
                "SELECT source, amount, at, expires_at, ref FROM credit_entries"
                " WHERE user_id=? ORDER BY at DESC, id DESC LIMIT 200", (user.user_id,))]
        return {"movements": movements, "balance": credits.balance_on(conn, user.user_id, now)}

    view = await db.run_read(job)
    rows = await entitlements.active(db, user.user_id, now=now)
    return render(request, "usage.html", user=user, now=now, **view, seats=rows)


# ---------------------------------------------------------------- 福利中心


@router.get("/benefits")
async def benefit_center(request: Request, db: DbDep, user: UserDep,
                         granted: str = "", error: str = ""):
    """福利中心：签到、活动码、邀请。

    签到和活动码发的是同一种东西——Plus 体验次数，进同一个余额（PRD 06）。
    """
    now = clock.now()
    checkin = await benefits.checkin_state(db, user.user_id, now=now)

    def job(conn: sqlite3.Connection) -> dict:
        codes = list(conn.execute(
            "SELECT code, at FROM promo_redemptions WHERE user_id=? ORDER BY at DESC",
            (user.user_id,)))
        referrals = list(conn.execute(
            "SELECT state, created_at FROM referrals WHERE inviter_id=?"
            " ORDER BY created_at DESC", (user.user_id,)))
        return {"codes": codes, "referrals": referrals,
                "balance": credits.balance_on(conn, user.user_id, now)}

    view = await db.run_read(job)
    return render(request, "benefits.html", user=user, now=now, checkin=checkin,
                  invite=_invite_link(user.user_id), granted=granted, error=error,
                  benefit_dot=not checkin.already and checkin.count < benefits.CHECKIN_LIMIT,
                  **view)


@router.post("/benefits/checkin")
async def do_checkin(db: DbDep, user: UserDep):
    """签到。今天已经签过也回同一页，只是不再发奖。"""
    try:
        result = await benefits.checkin(db, user.user_id, now=clock.now())
    except ChatShareError as exc:
        return RedirectResponse(f"/benefits?error={exc}", status_code=303)
    if result.already:
        return RedirectResponse("/benefits?error=今天已经签过了", status_code=303)
    return RedirectResponse(f"/benefits?granted={result.granted}", status_code=303)


# ---------------------------------------------------------------- 注销


@router.get("/account/delete")
async def delete_page(request: Request, user: UserDep, error: str = ""):
    return render(request, "delete.html", user=user, error=error,
                  delete_word=DELETE_WORD)


@router.post("/account/delete")
async def request_delete(request: Request, db: DbDep, user: UserDep,
                         password: str = Form(""), confirm: str = Form("")):
    """申请注销：先验密码，再验确认词。两样都要对才动账号。

    不做「输入邮箱确认」这类花样：邮箱不能证明是本人，密码能。
    """
    if confirm.strip() != DELETE_WORD:
        return render(request, "delete.html", status_code=400, user=user,
                      delete_word=DELETE_WORD,
                      error=f"确认词要一字不差地写成「{DELETE_WORD}」。")

    stored = await db.run_read(lambda conn: conn.execute(
        "SELECT password_hash FROM users WHERE user_id=?", (user.user_id,)).fetchone())
    if stored is None or not passwords.verify_password(password, stored["password_hash"]):
        return render(request, "delete.html", status_code=400, user=user,
                      delete_word=DELETE_WORD,
                      error="密码不正确，账号没有做任何改动。")

    await auth.request_deletion(db, user.user_id)

    # 撤销链接：注销不是立刻生效的，用户要有一条自己走回来的路。
    # 信发不出去不改变已经受理的事实，所以不因为发信失败而回滚——但要如实说。
    token, link = await _issue_cancel(db, user.user_id)
    emailed = "1"
    try:
        await mailer.send(user.email, "撤销注销申请",
                          f"你的账号已经进入注销等待期。如果这不是你本人的操作，"
                          f"点下面的链接可以撤销：\n\n{link}\n\n"
                          f"链接 {CANCEL_TTL // 3600} 小时内有效，只能用一次。\n")
    except mailer.MailError:
        emailed = "0"

    response = RedirectResponse(
        f"/account/delete/done?token={token}&emailed={emailed}", status_code=303)
    response.delete_cookie(session.COOKIE_NAME, path="/")
    return response


async def _issue_cancel(db, user_id: str) -> tuple[str, str]:
    """发一个撤销令牌。返回（令牌，链接）。"""
    token = ids.token()
    now = clock.now()

    def job(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO email_tokens(token, user_id, kind, expires_at) VALUES (?,?,?,?)",
            (token, user_id, "cancel_deletion", now + CANCEL_TTL))

    await db.run_write(job)
    return token, f"{config.settings.site_origin}/account/delete/cancel?token={token}"


@router.get("/account/delete/done")
async def delete_done(request: Request, token: str = "", emailed: str = "1"):
    """注销申请已受理。

    撤销链接也放在这一页上：信可能会发失败，或者用户当场就想反悔。
    把入口摆在他眼前，比让他去翻邮箱更像回事。
    """
    return render(request, "notice.html", user=None, title="注销申请已经提交",
                  message="所有设备都已退出。等待期内随时可以撤销，账号数据不会被动。"
                          + ("" if emailed == "1" else
                             "（撤销链接没能发到你的邮箱，请把这一页的地址留好。）"),
                  actions=({"href": f"/account/delete/cancel?token={token}",
                            "label": "撤销注销"},))


@router.get("/account/delete/cancel")
async def cancel_delete(request: Request, db: DbDep, token: str = ""):
    """撤销注销。等待期内随时可以走回来。

    令牌校验这里自己写了一遍（`auth` 里那两个同类函数是 verify 和 reset，
    没有给 cancel 留入口）。规则和它们一样：查得到、没用过、没过期，然后立刻标记用过。
    """
    if not token:
        return render(request, "notice.html", status_code=400, user=None, title="链接不完整",
                      message="撤销链接少了一段，请用邮件里的那一整条链接。")

    def job(conn: sqlite3.Connection) -> str:
        row = conn.execute(
            "SELECT user_id, expires_at, used_at FROM email_tokens"
            " WHERE token=? AND kind='cancel_deletion'", (token,)).fetchone()
        if row is None:
            raise NotFound("这个撤销链接无效。")
        if row["used_at"] is not None:
            raise Conflict("这个链接已经用过了。")
        if int(row["expires_at"]) <= clock.now():
            raise Denied("这个链接已经过期，请联系我们处理。")
        conn.execute("UPDATE email_tokens SET used_at=? WHERE token=?",
                     (clock.now(), token))
        return str(row["user_id"])

    try:
        user_id = await db.run_write(job)
    except ChatShareError as exc:
        return render(request, "notice.html", status_code=400, user=None,
                      title="撤销没有完成", message=str(exc))

    await auth.cancel_deletion(db, user_id)
    return render(request, "notice.html", user=None, title="注销申请已经撤销",
                  message="账号恢复成正常状态，原来的订单和到期时间都没有变。",
                  actions=({"href": "/login", "label": "重新登录"},))
