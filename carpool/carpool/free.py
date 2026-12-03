"""免费席位：验证邮箱之后可以领一个。

## 一人一个，而且不限期

和 V2 一样（它那张 `free_mounts` 表的主键就是 `user_id`）：一个人领一次，
领到就一直用。所以这里**不给免费席位设到期日**——但那不等于给票开一个后门：
它照样是一张普通的权益，到期时间照样从订单流水重算出来，只不过那笔订单是
`days = 3650` 天、金额 0 的「赠送单」。

这样做的理由很实际：票的一生（到期、保留期、续费、换号、放座）全都长在
同一条重算路径上，免费席位要是走另一条路，那另一条路的每一个分支都要重写
一遍，而且以后每加一条规则都要记得改两处。

## 为什么要有这个入口

池子里有 17 个 Free 号（`purpose='free'`）——那是免费车队，**不是拿来卖的**，
是给还没付钱的人用的。领不到的话，那 17 个号一个都动不起来。

## 门槛：验证邮箱，而且现在没有能用的付费票

验证邮箱是产品定的（邮箱是订单的归属依据）。第二条是我加的，理由是
**免费车队是稀缺的共享资源**：一个手里已经有付费票的人再来占一个座位，
挤掉的是一个本来会因此看到这个产品的人。已经到期、在保留期里的不算
「有付费票」——那时候他已经没有能用的席位了，该让他先领上车。
"""

from __future__ import annotations

import sqlite3

from . import allocate, clock, entitlements, ids

# 免费车队的车是 **14 人车**。这是产品决定，来源是一道算不出来的题：
#
# V2 现在挂着 **109 个**免费用户，而搬过来的免费号是 17 个。按 5 人一车，
# 17 × 5 = 85 个位子——**装不下**，至少 22 个人领不到位子，另有 72 个人
# 保不住自己的座位号（座位号决定他看得见哪些对话，所以那等于丢历史）。
# V2 自己一辆车最多塞过 14 个人，按 14 算：17 × 14 = 238，109 个人全都有位子，
# 还剩 129 个给新人。
#
# 代价说清楚：免费车上单人分到的额度是 1/14。那是 V2 的现状，不是变差；
# 「免费这一段挤」本来就是它和付费的区别。等哪天真要收紧，改这一个数
# 加上一句公告，而不是让 22 个人在切换当天发现自己是那个没位子的人。
FREE_SEATS = 14

# 「不限期」的写法：十年。见模块文档——它是一张普通票，只是天数很长。
FREE_DAYS = 3650

# 赠送单的渠道名。对账时一眼看得出这一单没有钱进来。
FREE_PROVIDER = "free"


class AlreadyHas(RuntimeError):
    """已经有一张了，或者有能用的付费票。消息给用户看。"""


def have_on(conn: sqlite3.Connection, user_id: str) -> entitlements.Entitlement | None:
    """这个人的免费席位（还在的）。"""
    row = conn.execute(
        """SELECT * FROM entitlements
           WHERE user_id=? AND tier='free' AND state <> ?
           ORDER BY ends_at DESC LIMIT 1""",
        (user_id, entitlements.REVOKED),
    ).fetchone()
    return entitlements._row_to(row) if row else None


def claim_on(conn: sqlite3.Connection, user_id: str,
             at: int | None = None) -> entitlements.Entitlement:
    """领一个免费席位。领不到就抛（`AlreadyHas` / `SoldOut`）。

    顺序是**先占座后开票**：位子拿不到就什么都不写，用户看到的是「暂时满了」，
    而不是一张没有座位的票。
    """
    at = clock.now() if at is None else at
    if have_on(conn, user_id) is not None:
        raise AlreadyHas("你已经领过免费席位了")

    for ent in entitlements.of_user_on(conn, user_id):
        if ent.tier != "free" and ent.usable(at):
            raise AlreadyHas("你有还能用的付费席位，先用它；到期之后可以回来领")

    account_id, seat = allocate.reserve_on(conn, "free", FREE_SEATS,
                                           purpose="free")
    order_id = ids.order()
    conn.execute(
        """INSERT INTO orders(order_id, user_id, offer_id, kind, entitlement_id,
                              tier, seats, days, amount_minor, status, provider,
                              created_at, paid_at)
           VALUES (?,?,?,'purchase',NULL,'free',?,?,0,'paid',?,?,?)""",
        (order_id, user_id, _free_offer_id(conn), FREE_SEATS, FREE_DAYS,
         FREE_PROVIDER, at, at),
    )
    ent = entitlements.open_on(conn, user_id, "free", FREE_SEATS, order_id, at)
    allocate.assign_on(conn, ent.entitlement_id, "free", FREE_SEATS, at=at,
                       account_id=account_id, seat=seat)
    return ent


def _free_offer_id(conn: sqlite3.Connection) -> str:
    """赠送单挂在哪一项商品上。

    `offer_id` 有外键，而 Free **不是一个在卖的商品**（它不在 18 项里）。
    所以挂到最便宜的那一项上——价格用不到（这一单金额是 0），
    它只是满足外键，同时让后台看到这一单时知道它属于免费那一段。
    """
    row = conn.execute(
        "SELECT offer_id FROM offers ORDER BY price_minor LIMIT 1").fetchone()
    if row is None:
        raise RuntimeError("价表是空的，先跑 offers.sync_on")
    return str(row["offer_id"])


def left_on(conn: sqlite3.Connection) -> int:
    """免费车队还能坐几个人。页面上那句「暂时满了」用它。"""
    return allocate.seats_left_on(conn, "free", FREE_SEATS, purpose="free")
