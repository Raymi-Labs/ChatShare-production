"""权益：到期时间是怎么算出来的。

## 核心决定：到期时间从流水重算，不是一个被反复改的字段

`entitlements.ends_at` 是**结果缓存**。真相在 `orders` 里，算法是把这个用户的
已付款订单按付款时间走一遍：

    ends_at = 0
    for order in 按 paid_at 排序的已付款订单:
        ends_at = max(ends_at, order.paid_at) + order.days * DAY

那个 `max` 一个式子表达了两条规则，这是它值得写下来的原因：

  * **没到期就续费** → `ends_at` 比 `paid_at` 大，从原到期日往后加。早续不吃天数。
  * **已到期或在保留期** → `paid_at` 比 `ends_at` 大，从付款时重新起算。

PRD R1 明确要的是后一种（「10 月 1 日到期，10 月 3 日续 30 天，用到 11 月 2 日」）。

退款**不是把订单删掉，也不是把状态改掉**，而是单独记一个退款时间；重算时
跳过它们。所以退掉中间那一笔，剩几笔就按几笔算，不需要为退款写任何特例。

## 为什么要能重算，而不是每次 UPDATE 一下

因为「退款之后到期时间应该是多少」这个问题，用 UPDATE 是答不对的。
用户买 30 天、续 30 天、然后退掉第一笔——减掉 30 天是错的，正确答案是
「只拿第二笔重新走一遍」。重算天然就对，不需要为退款写特例。

## 同一秒的两笔订单

付款回调可能批量到达，两笔订单的 `paid_at` 相同。这时按 `order_id` 排序
就是按随机值排序，**重算两次会得到不同的结果**。所以排序键是
`(paid_at, order_id)`——`order_id` 不表达业务含义，但它稳定，
而稳定比「正确的顺序」更重要：同一秒内两种顺序的结果差异最多一天，
而结果会漂移这件事会让对账永远对不上。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from . import allocate, clock, ids, offers, seats
from .db import one

ACTIVE = "active"
EXPIRED = "expired"
REVOKED = "revoked"

# 到期之后位子还留多久，**按本次购买的时长**（`docs/PRICING.md` 那张表）。
#
# 2026-10-14 有过一版「新订单统一 3 天」，2026-10-15 用户要求恢复成这张表：
# 买了 90 天的人，到期后应该有多几天回去续费，而不是和 7 天卡一样只有 1 天。
RETENTION_BY_DAYS = {7: 1, 30: 3, 90: 6}

# 时长不在表里时用几天。迁移来的旧订单可能有别的时长，而「给一个比谁都短的
# 保留期」会把一个还能续费回来的人挤出去——保守的方向是多留一会儿。
RETENTION_FALLBACK_DAYS = 3


@dataclass(frozen=True)
class Entitlement:
    entitlement_id: str
    user_id: str
    tier: str
    seats: int
    starts_at: int
    ends_at: int
    retained_until: int
    state: str

    def usable(self, at: int) -> bool:
        """现在能不能进聊天。到期即停，保留期内也不能用。"""
        return self.state == ACTIVE and self.ends_at > at

    def in_retention(self, at: int) -> bool:
        """到期了，但位子还留着，续费能回原座。"""
        return self.ends_at <= at < self.retained_until


def _row_to(row: sqlite3.Row) -> Entitlement:
    return Entitlement(
        entitlement_id=row["entitlement_id"], user_id=row["user_id"],
        tier=row["tier"], seats=row["seats"], starts_at=row["starts_at"],
        ends_at=row["ends_at"], retained_until=row["retained_until"],
        state=row["state"],
    )


def retention_days(purchased_days: int) -> int:
    """这次购买时长对应几天保留期。见 `RETENTION_BY_DAYS`。"""
    return RETENTION_BY_DAYS.get(int(purchased_days), RETENTION_FALLBACK_DAYS)


def replay_on(conn: sqlite3.Connection, entitlement_id: str) -> tuple[int, int]:
    """从订单流水重算到期时间，返回 `(ends_at, retained_until)`。

    这是本模块的核心。任何改动了订单的操作（付款、退款）之后都应该调它，
    而不是自己去加减 `ends_at`。

    **补时也在这条流水里。** 它是管理员给的（客服补偿一次故障），存在
    `compensations` 里，与付款按业务事件的时间和序号一起重放。不在这里加的话，
    下一次重算（用户续费、退一笔款、后台任务）就把它抹掉了——
    而用户已经在客服那里得到过承诺。这正是「补时是流水」的意思。
    """
    events = conn.execute("""
        SELECT o.paid_at AS happened_at, ev.sequence, 'order' AS kind, o.days AS value
        FROM entitlement_events ev JOIN orders o ON ev.kind='order' AND ev.ref=o.order_id
        WHERE o.entitlement_id=? AND o.status='paid' AND o.refunded_at=0 AND o.days>0
        UNION ALL
        SELECT c.created_at AS happened_at, ev.sequence, 'compensation', c.seconds
        FROM entitlement_events ev JOIN compensations c ON ev.kind='compensation' AND ev.ref=c.compensation_id
        WHERE c.entitlement_id=? ORDER BY happened_at,sequence
        """, (entitlement_id, entitlement_id)).fetchall()
    ends_at = 0
    last_days = 0
    pending_adjustment = 0
    for event in events:
        if event["kind"] == "order":
            ends_at = max(ends_at, event["happened_at"]) + event["value"] * clock.DAY
            if not last_days:
                # Refunds can remove the purchase that preceded a compensation.
                ends_at += pending_adjustment
            last_days = event["value"]
        elif last_days:
            ends_at += event["value"]
        else:
            pending_adjustment += event["value"]
    if not last_days:
        return 0, 0

    # 保留期跟**最近这一笔**走的：它决定了现在这个到期时间，而用户是按
    # 「我这次买了多久」理解自己有多少缓冲的。
    return ends_at, ends_at + retention_days(last_days) * clock.DAY


def _apply_replay(conn: sqlite3.Connection, entitlement_id: str, at: int) -> Entitlement:
    """重算并写回缓存，顺带把状态和席位调对。

    **到期时顺手把席位转成保留**，不等后台任务来做。原因是实测踩到的：
    重算可以在任何时刻发生（退款、续费付款到达），而后台任务是 60 秒一轮。
    如果这里只写 `state=expired` 就走了，那 60 秒里席位还挂在 `active` 上，
    而 `settle_expiries_on` 之后只看 `state=active` 的权益——**它再也不会来
    收这一条**，席位就永远停在 active 状态。

    后果不是「少了个状态」：保留期内续费时 `revive_on` 找不到 `retained` 的行，
    于是给用户分了一个新席位，而他所有的对话都在旧席位上。
    真机走到这一步才发现的（用户从保留期续费，拿到 seat-2 而不是 seat-1）。
    """
    ends_at, retained_until = replay_on(conn, entitlement_id)
    if ends_at == 0:
        # 一笔已付款订单都不剩（全退了）。权益作废，位子立刻放出来——
        # 留着它等于占着一个没人付钱的位子。
        state = REVOKED
        seats.release_on(conn, entitlement_id, at=at)
    elif ends_at > at:
        state = ACTIVE
    else:
        state = EXPIRED
        seats.retain_on(conn, entitlement_id)
    conn.execute(
        "UPDATE entitlements SET ends_at=?, retained_until=?, state=? WHERE entitlement_id=?",
        (ends_at, retained_until, state, entitlement_id),
    )
    return get_on(conn, entitlement_id)


def find_on(conn: sqlite3.Connection, user_id: str, tier: str,
            seat_count: int) -> Entitlement | None:
    """这个用户在这个档位上已有的权益，用来判断是续费还是新买。

    **按 tier + 席位数配对**，而不是只按 tier：同档位不同车型是不同的商品，
    续费不能跨车型（跨了会影响同车其他人买到的东西）。

    包含已到期的——保留期内续费要能找到它，才能回原座。
    已作废的（退款退干净了）不算，那张票的历史已经结束。
    """
    row = conn.execute(
        """SELECT * FROM entitlements
           WHERE user_id=? AND tier=? AND seats=? AND state <> ?
           ORDER BY ends_at DESC LIMIT 1""",
        (user_id, tier, seat_count, REVOKED),
    ).fetchone()
    return _row_to(row) if row else None


def get_on(conn: sqlite3.Connection, entitlement_id: str) -> Entitlement:
    row = one(conn, "SELECT * FROM entitlements WHERE entitlement_id=?", entitlement_id)
    if row is None:
        raise KeyError(entitlement_id)
    return _row_to(row)


def of_user_on(conn: sqlite3.Connection, user_id: str) -> list[Entitlement]:
    """这个用户的全部权益，Dashboard 用。

    排序就是卡片的顺序：**能用的在前**，然后按到期时间从近到远。
    作废的不显示——它没有任何可操作性，留着只是噪音。
    """
    now = clock.now()
    rows = conn.execute(
        """SELECT * FROM entitlements WHERE user_id=? AND state <> ?
           ORDER BY (ends_at > ?) DESC, ends_at ASC""",
        (user_id, REVOKED, now),
    ).fetchall()
    return [_row_to(row) for row in rows]


def open_on(conn: sqlite3.Connection, user_id: str, tier: str, seat_count: int,
            order_id: str, at: int) -> Entitlement:
    """新开一张权益。调用方必须已经把订单标成 paid——**本函数从流水读天数**。

    不接受 `days` 参数，这是故意的：天数只有一个来源（订单），
    传进来就等于开了第二个来源，而两个来源会漂移。
    """
    entitlement_id = ids.entitlement()
    conn.execute(
        """INSERT INTO entitlements(entitlement_id, user_id, tier, seats,
                                    source_order_id, starts_at, ends_at,
                                    retained_until, state, created_at)
           VALUES (?,?,?,?,?,?,0,0,?,?)""",
        (entitlement_id, user_id, tier, seat_count, order_id, at, ACTIVE, at),
    )
    conn.execute("UPDATE orders SET entitlement_id=? WHERE order_id=?",
                 (entitlement_id, order_id))
    return _apply_replay(conn, entitlement_id, at)


def extend_on(conn: sqlite3.Connection, entitlement_id: str, at: int,
              *, account_id: str = "", seat: str = "") -> Entitlement:
    """续费：重算。

    没有「加天数」这个动作——加法在 `replay_on` 里，而它看的是订单。
    这样续费和退款走的是同一条路。

    席位的规则一句话：**手里还有位子就留着，位子已经放掉了才拿新的。**

    这里曾经写成「`revive_on` 失败就拿新座」，而那是错的：`revive_on` 只认
    `retained` 这一种状态。用户在到期后、后台任务（60 秒一轮）跑到之前续费时，
    席位还挂在 `active` 上，于是 revive 返回 False，然后**给了他一个新席位**——
    他所有的对话都在旧席位上，登进去看到的是一个空的 ChatGPT。
    真机走到这一步才发现的。

    所以判据改成「现在还占着位子吗」（`seat_of` 认 active 和 retained 两种），
    而不是「能不能从保留态转回来」。
    """
    ent = get_on(conn, entitlement_id)
    if ent.in_retention(at) or ent.ends_at <= at:
        if seats.seat_on(conn, entitlement_id) is None:
            # 保留期过了，位子已经卖给别人了。拿一个新的（没有就 SoldOut）。
            #
            # 新位子可能落在另一个号上——原来那个号也许已经下线、或者满了。
            # 用户回到聊天时会看到自己那些对话是只读的（PRD 05 Q53），
            # 因为它们在旧号上，而旧号的归属已经放掉了。
            allocate.assign_on(conn, entitlement_id, ent.tier, ent.seats,
                               exclusive=ent.seats == offers.EXCLUSIVE_SEATS, at=at,
                               account_id=account_id, seat=seat)
        else:
            # 还占着——保留态转回在用；已经是在用就什么都不做。
            seats.revive_on(conn, entitlement_id)
    return _apply_replay(conn, entitlement_id, at)


def settle_expiries_on(conn: sqlite3.Connection, at: int) -> tuple[int, list[seats.Seat]]:
    """把该到期的标成到期、该放的位子放掉。后台任务调用。

    返回 `(到期数, 放掉的席位)`。两件事分开做，因为它们之间隔着 3 天的保留期。

    **席位要连号一起返回出去**：镜像那边还记着这些席位的内容归属，位子卖给
    下一个人之前必须让它忘掉。而席位号是**按号作用域**的，只说 `seat-1`
    它不知道清哪个号——所以返回的是一个 (账号, 席位号) 的配对。
    这个函数在写事务里，发不了网络请求，所以由调用方做。
    """
    expiring = conn.execute(
        "SELECT entitlement_id FROM entitlements WHERE state=? AND ends_at<=?",
        (ACTIVE, at),
    ).fetchall()
    for row in expiring:
        conn.execute("UPDATE entitlements SET state=? WHERE entitlement_id=?",
                     (EXPIRED, row["entitlement_id"]))
        seats.retain_on(conn, row["entitlement_id"])

    releasing = conn.execute(
        """SELECT entitlement_id FROM entitlements
           WHERE state=? AND retained_until>0 AND retained_until<=?""",
        (EXPIRED, at),
    ).fetchall()
    freed = [found for found in
             (seats.release_on(conn, row["entitlement_id"], at=at) for row in releasing)
             if found is not None]
    return len(expiring), freed
