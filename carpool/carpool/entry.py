"""进入聊天：一次性票据。

## 为什么需要票据，而不是直接跳转

业务站和镜像是两个进程、两个域名。用户在业务站登录，但聊天发生在镜像上——
镜像需要知道「这是谁、他坐哪个席位」。

票据做两件事，都**不能让客户端代劳**：

  1. 在镜像那边建立身份（跨域，业务站的 cookie 过不去）
  2. **把席位绑在服务端**——没有它，镜像只能相信客户端报上来的席位号，
     那等于用户可以自己挑要坐谁的位子，而席位号决定了他能看到谁的会话

第 2 条是这一层存在的真正理由。它替代的是现在那个「谁都能点」的替身页，
所以它是一个**新的安全边界**，下面每条性质都有测试守着。

## 60 秒

票据在 URL 里，会进浏览器历史，也可能通过 Referer 泄漏给第三方。
窗口要短到「够跳一次」，不是「够用一会儿」。

## 一次性靠原子写入

`UPDATE ... WHERE used_at = 0` 然后看 `rowcount`，**不是「先查再写」**。
并发下先查再写会漏：两个请求都查到「没用过」，然后都写成功。

## 失败不区分原因

不存在、过期了、用过了——都抛同一个错。区分开只是告诉试探的人哪一步对了。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from . import accounts, clock, entitlements, ids, seats
from .errors import Denied, NotFound

# 票据有效期。见模块文档。
TTL = 60


@dataclass(frozen=True)
class Grant:
    user_id: str
    # 哪个上游号。席位号是**按号作用域**的（每个号都有自己的 seat-1），
    # 所以只给席位号的话，镜像不知道该打开哪个号的会话。
    account_id: str
    seat: str
    # 这个席位的权益什么时候到期。镜像把它写进进门凭证——
    # 凭证活得比权益长，就等于到期之后还能进来。
    ends_at: int
    binding_id: str = ""
    grant_id: str = ""


def issue_on(conn: sqlite3.Connection, user_id: str, at: int,
             entitlement_id: str = "", *, session_ref: str = "") -> str:
    """发一张票据，返回票据值。

    席位和号**在这一刻就定下来**并写进票据行。不在兑换时再解析一次，
    因为两次解析可能得到不同结果（中间可能到期、可能换座），
    而用户看到的应该是他点击那一刻的那个位子。

    没有可用权益时 `Denied`——这不是错误配置，是他还没买或者已经到期。

    `entitlement_id` 是**他点的那张卡**。不传的话（老页面、直接 POST）
    仍旧取最晚到期的那张——那条路是给「只有一张权益」的人留的。
    多权益的人（Plus + Pro 并存是产品明确支持的）**必须**带上它：
    概览页上三张卡、三个「进入聊天」按钮，不带的话服务端只能挑一张，
    另外两张就等于进不去——卡片画出来了却点不到，比不画更糟。
    """
    user = conn.execute("SELECT status, deleted_at, auth_version FROM users WHERE user_id=?", (user_id,)).fetchone()
    if user is None or user["status"] != "active" or user["deleted_at"]:
        raise Denied("用户不可用")
    usable = [
        ent for ent in entitlements.of_user_on(conn, user_id) if ent.usable(at)
    ]
    if not usable:
        raise Denied("没有可用的权益，请先购买或续费")

    if entitlement_id:
        # **归属要在这里判**：这是用户提交上来的东西。带上别人的权益号
        # 就该被拒——票据是拿号主的凭据换来的，给错人等于让他看别人的会话。
        picked = [e for e in usable if e.entitlement_id == entitlement_id]
        if not picked:
            raise Denied("这张权益不属于你，或者已经不能用了")
        ent = picked[0]
    else:
        # 多张权益时用最晚到期的那张：它最可能是用户刚买的。
        ent = max(usable, key=lambda e: e.ends_at)
    where = seats.seat_on(conn, ent.entitlement_id)
    if where is None or not where.account_id:
        # 权益有效但没绑席位，这是数据不一致，不该发生。
        # 报出来而不是悄悄给一个默认席位——给错席位等于让他看别人的会话。
        # `account_id` 为空也一样：迁移来的旧行只记了席位号，没有号，
        # 而「哪个号」正是镜像接下来要用的那一半。
        raise Denied("席位尚未分配，请联系客服")

    # **号的开关关着就别发票据。** 席位的号被停用时（号主的会话没了、还在
    # 等重新收割），票据照样发得出来——而乘客到了镜像那一边才会看到一个
    # **匿名的上游页面**（「付了钱进去，看到别人家的登录页」），并且没有人
    # 会在后台看到这件事：他没报障，日志里也只有一次 200。
    #
    # 2026-10-15 真库里有 17 个免费号是这种状态（107 个免费乘客坐在上面），
    # 所以这不是一条理论上的分支。
    #
    # 挡在这里而不是挡在概览页：概览页那一下只是**少一个按钮**，而绕过它
    # 很容易（收藏夹、后退、直接 POST）。判据是「他进不去」，就该在发票据的
    # 地方判。
    account = accounts.get_on(conn, where.account_id)
    if account["status"] != "active":
        raise Denied("这辆车的号暂时不可用，我们正在处理。你的权益不受影响，"
                     "修好之后照常进来——不用重新购买。")

    ticket = ids.token()
    conn.execute(
        """INSERT INTO entry_tickets(ticket, user_id, seat, account_id,
                                     created_at, expires_at, binding_id, auth_version, session_ref)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (ticket, user_id, where.seat, where.account_id, at, at + TTL, where.binding_id, user["auth_version"], session_ref),
    )
    return ticket


def consume_on(conn: sqlite3.Connection, ticket: str, at: int) -> Grant:
    """用掉一张票据，返回它绑的身份、号和席位。

    必须在**写事务**里调用：单次使用靠的是原子 UPDATE。
    """
    row = conn.execute(
        "SELECT user_id, seat, account_id, expires_at, used_at, binding_id, auth_version, session_ref"
        " FROM entry_tickets WHERE ticket=?",
        (ticket,),
    ).fetchone()
    if row is None or row["used_at"] != 0 or row["expires_at"] <= at:
        raise NotFound("进入链接无效或已过期，请重新从网站进入")

    if not _user_authorized(conn, row, at):
        raise NotFound("进入链接无效或已过期，请重新从网站进入")

    # 条件是 used_at = 0：两个并发请求里只有一个 rowcount 是 1。
    cur = conn.execute(
        "UPDATE entry_tickets SET used_at=? WHERE ticket=? AND used_at=0",
        (at, ticket),
    )
    if cur.rowcount != 1:
        raise NotFound("进入链接无效或已过期，请重新从网站进入")

    # 到期时间在兑换这一刻读，不在发票时存：60 秒里可能刚好续了费。
    # 找不到（这一分钟里刚好到期或被退款）就当票据无效——
    # 给一个没有期限的凭证，比拒绝一次进门的后果大得多。
    #
    # 席位也要重新比对，而且是**连号一起**：他可能在这 60 秒里续费到了
    # 另一个号上（保留期过了，旧位子卖掉了）。这时票据指的是他已经不在的
    # 那个位子，放他进去等于让他看到那个位子上现在是谁的对话。
    ends = [
        ent.ends_at for ent in entitlements.of_user_on(conn, row["user_id"])
        if ent.usable(at)
        and (found := seats.seat_on(conn, ent.entitlement_id)) is not None
        and found.seat == row["seat"] and found.account_id == row["account_id"]
        and found.binding_id == row["binding_id"]
    ]
    if not ends:
        raise NotFound("进入链接无效或已过期，请重新从网站进入")

    return Grant(user_id=row["user_id"], account_id=row["account_id"],
                 seat=row["seat"], ends_at=max(ends), binding_id=row["binding_id"], grant_id=ticket)


def sweep_on(conn: sqlite3.Connection, at: int) -> int:
    """清掉过期票据。后台任务调用。

    过期的票据已经不能用了（`consume_on` 会拒），删它只是不让表无限长。
    """
    cur = conn.execute("DELETE FROM entry_tickets WHERE expires_at <= ? AND (used_at=0 OR created_at<?)", (at, at - 31 * 86400))
    return cur.rowcount


def _user_authorized(conn, row, at: int) -> bool:
    user = conn.execute("SELECT status,deleted_at,auth_version FROM users WHERE user_id=?", (row["user_id"],)).fetchone()
    if user is None or user["status"] != "active" or user["deleted_at"] or user["auth_version"] != row["auth_version"]:
        return False
    if row["session_ref"]:
        session = conn.execute("SELECT 1 FROM sessions WHERE sid=? AND user_id=? AND revoked_at=0 AND expires_at>?",
                               (row["session_ref"], row["user_id"], at)).fetchone()
        if session is None:
            return False
    return True


def validate_on(conn, grant_id: str, account_id: str, seat: str, binding_id: str, at: int) -> bool:
    row = conn.execute("SELECT * FROM entry_tickets WHERE ticket=? AND used_at>0", (grant_id,)).fetchone()
    if row is None or not _user_authorized(conn, row, at) or row["created_at"] + 30*86400 <= at:
        return False
    if (row["account_id"], row["seat"], row["binding_id"]) != (account_id, seat, binding_id):
        return False
    account = accounts.get_on(conn, account_id)
    if account["status"] != "active":
        return False
    if account["egress_id"]:
        egress = conn.execute("SELECT state FROM egress WHERE egress_id=?", (account["egress_id"],)).fetchone()
        if egress is None or egress["state"] == "off":
            return False
    return any(ent.usable(at) and (where := seats.seat_on(conn, ent.entitlement_id)) is not None
               and where.binding_id == binding_id for ent in entitlements.of_user_on(conn, row["user_id"]))
