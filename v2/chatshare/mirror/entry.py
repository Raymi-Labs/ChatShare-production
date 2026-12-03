"""进入聊天域：一次性票据 + 席位解析（方案 6.3）。

**四跳压成一跳，但票据不能省。**

老系统那条链是 `/chat/enter → /chat/start → /chat/authorize → /chat/consume →`
聊天页，中位数 1.5–2 秒，其中 95% 以上是网络往返，而且中间跨了两台机器。
每一跳的服务端处理只有 37–111 毫秒。

压成一跳省下的是那三次往返，**不是票据本身**。票据做两件事，都不能由客户端代劳：

  1. **在聊天域建立登录态**——聊天域和主站是两台机器、两个域名。
  2. **把席位绑在服务端**——票据里写着这个用户该坐哪个号。没有它，聊天域就只能
     相信客户端报上来的账号编号，那等于用户可以自己挑要坐谁的号。

一次性靠 `used_at` 的原子写入，不靠「先查再写」——并发下先查再写会漏。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from chatshare import clock, config, ids
from chatshare.commerce import credits
from chatshare.db import Db
from chatshare.errors import Denied, NoCapacity, NotFound

# 票据有效期。它在 URL 里，会进浏览器历史和可能的 Referer，
# 所以窗口要短到「够跳一次」而不是「够用一会儿」。
TICKET_TTL = 60


@dataclass(frozen=True)
class SeatRef:
    user_id: str
    account_id: str
    exclusive: bool
    tier: str


async def resolve_seat(db: Db, user_id: str) -> SeatRef:
    """这个用户现在该坐哪个号。

    三种来源，按优先级：付费席位 → 试用挂载 → Free 挂载。
    一路都没有说明他既没买也没在试用——那不是错误配置，是还没开始用。

    **不缓存**。席位会因为换号、到期、故障随时变，缓存一次就会让用户
    连到一个已经不属于他的号。这个查询是本地库上的几次索引查找。
    """
    now = clock.now()
    # 放在这里而不是模块顶层：`mirror` 引用 `pool` 是允许的（见 test_layering），
    # 但只有这一个函数要它，本地导入让「谁依赖谁」在文件里一眼看得见。
    from chatshare.pool import allocate

    def job(conn: sqlite3.Connection) -> SeatRef | None:
        row = conn.execute(
            """SELECT s.account_id, e.tier, e.vehicle
               FROM seats s JOIN entitlements e ON e.entitlement_id = s.entitlement_id
               WHERE e.user_id = ? AND s.state = 'active' AND e.state = 'active'
                 AND e.ends_at > ?
               ORDER BY e.ends_at DESC LIMIT 1""",
            (user_id, now),
        ).fetchone()
        if row is not None:
            return SeatRef(user_id, row["account_id"], row["vehicle"] == 1, row["tier"])

        # 挂载记录**要问一句这辆车现在还收不收他**。号会被判繁忙、会被下线，
        # 而挂载记录不会自己消失；读出来直接用，用户就被钉死在一个不能用的号上——
        # 实测：试用用户卡在一辆繁忙的车上，每次进入都是「服务繁忙」，
        # 而 `mount_trial` 里的换车逻辑写得很好，只是永远走不到。
        trial = conn.execute(
            "SELECT account_id FROM trial_mounts WHERE user_id=? AND state='active' LIMIT 1",
            (user_id,),
        ).fetchone()
        if trial is not None and allocate.trial_accepts(conn, trial["account_id"]):
            return SeatRef(user_id, trial["account_id"], False, "plus")

        free = conn.execute(
            "SELECT account_id FROM free_mounts WHERE user_id=? LIMIT 1", (user_id,),
        ).fetchone()
        if free is not None and allocate.free_accepts(conn, free["account_id"]):
            return SeatRef(user_id, free["account_id"], False, "free")

        return None

    seat = await db.run_read(job)
    if seat is not None:
        return seat

    # 三种都没有：**给他挂一个**。这一步以前是缺的——`mount_trial` / `mount_free`
    # 写好了却没有任何调用点，结果免费用户永远解析不到席位，一进聊天就被拒。
    # 换句话说 Free 档等于不存在，而它是引流入口。
    #
    # 挂在哪一类车上，看他还剩不剩体验次数：
    #   有次数 → 上拼车号（试用），次数用完 → 坐公益车队（Free）。
    # 这个分法写在 PRD Q57/Q58 里：体验次数就是「试一下 Plus」，用完转 Free。
    remaining = await credits.balance(db, user_id, now=now)
    if remaining > 0:
        try:
            mount = await allocate.mount_trial(db, user_id, at=now)
            return SeatRef(user_id, mount.account_id, False, "plus")
        except NoCapacity:
            # 试用号满员就先用 Free（`mount_trial` 自己也建议这么做）。
            # 这不是兜底：体验次数不会被消耗掉，下一轮有空位时他自然会上车。
            pass

    mount = await allocate.mount_free(db, user_id, at=now)
    return SeatRef(user_id, mount.account_id, False, "free")


def chat_origin(exclusive: bool) -> str:
    origins = config.settings.chat_origins
    origin = origins.get("pro" if exclusive else "plus") or origins.get("free", "")
    if not origin:
        raise Denied("聊天域未配置。")
    return origin


async def issue(db: Db, user_id: str) -> tuple[str, SeatRef]:
    """发一张票据。返回（票据值，席位）。

    席位在这一刻就定下来了，写进票据——**不让浏览器在下一步再告诉我们要坐哪个号**。
    返回席位是让调用方直接拿去做跳转，不必再解析一次（席位的解析结果必须和
    写进票据的那一份是同一个，分两次解析就可能漂移）。
    """
    seat = await resolve_seat(db, user_id)
    # **先确认能跳再写。** 聊天域没配是一个配置错误，而 `resolve_seat` 会顺手
    # 给免费用户挂一个号——那是一次真实的写入。先写再失败的话，库里会留下一张
    # 永远用不到的票据和一个挂载，而错误信息指向的是配置，没人会往这里查。
    chat_origin(seat.exclusive)
    ticket = ids.token()
    now = clock.now()

    def job(conn: sqlite3.Connection) -> None:
        conn.execute(
            """INSERT INTO entry_tickets(ticket, user_id, account_id, exclusive,
                                         created_at, expires_at)
               VALUES (?,?,?,?,?,?)""",
            (ticket, user_id, seat.account_id, 1 if seat.exclusive else 0,
             now, now + TICKET_TTL),
        )

    await db.run_write(job)
    return ticket, seat


async def consume(db: Db, ticket: str) -> SeatRef:
    """用掉一张票据。**原子地**标记已用——并发下先查再写会漏。"""
    now = clock.now()

    def job(conn: sqlite3.Connection) -> tuple[str, str, int, str] | None:
        row = conn.execute(
            """SELECT user_id, account_id, exclusive, expires_at, used_at
               FROM entry_tickets WHERE ticket=?""",
            (ticket,),
        ).fetchone()
        if row is None or row["used_at"] is not None or row["expires_at"] <= now:
            return None
        # 条件是 used_at IS NULL：两个并发请求只有一个 rowcount 是 1。
        cur = conn.execute(
            "UPDATE entry_tickets SET used_at=? WHERE ticket=? AND used_at IS NULL",
            (now, ticket),
        )
        if cur.rowcount != 1:
            return None
        tier = conn.execute(
            "SELECT plan_type FROM accounts WHERE account_id=?",
            (row["account_id"],),
        ).fetchone()
        return (row["user_id"], row["account_id"], row["exclusive"],
                tier["plan_type"] if tier else "plus")

    result = await db.run_write(job)
    if result is None:
        # 不区分「不存在」「过期」「用过」——区分开只是告诉试探的人哪一步对了。
        raise NotFound("进入链接无效或已过期，请重新从网站进入。")
    user_id, account_id, exclusive, tier = result
    return SeatRef(user_id, account_id, bool(exclusive), tier)


async def sweep_expired(db: Db) -> int:
    """清掉过期票据。后台任务调用。"""
    def job(conn: sqlite3.Connection) -> int:
        cur = conn.execute("DELETE FROM entry_tickets WHERE expires_at <= ?",
                           (clock.now(),))
        return cur.rowcount

    return await db.run_write(job)
