"""席位：谁坐在哪个号的哪个位子上。

## 席位号是按号作用域的

每个上游号都有自己的 `seat-1`、`seat-2`……所以「一个位子」在这张表里是
**两个字符串**：哪一个号，和号上的哪一个位子。只记席位号的那一版存在过，
它是单号时代的形状；多号之后它答不了「seat-2 是哪个号的 seat-2」。

席位号的**名字**不是我们能定的，它是镜像认的那个形状（`seat-N`），
改一个字符就等于把所有人已有的会话判给别人。所以它由 `allocate` 统一生成。

## 为什么是只追加

绑定表没有 UPDATE，也没有 DELETE。「他现在坐哪」是「最后一行 active 或
retained」，而不是一个字段。多出来的那点查询换来一件事：
**「他为什么坐这里」永远答得出来**——整条历史都在表里。
退款、过期、续费回座，每一步都是新的一行。

## 三种状态的分工

  active    正在用
  retained  到期了但在保留期内，**位子还占着**，续费能回来
  released  放出来了，别人可以买

`retained` 算占用，这一条很容易写错：不算的话，就把一个还能续费回来的人的
位子卖给了别人，而他回来时车已经满了。

## 一辆车上的一个位子只有一个主人

这条由迁移 0003 的部分唯一索引 `uniq_seat_held` 保证，不是这里查一次。
两个人坐在同一个席位上意味着他们互相看得见对方的对话，而这件事必须
**不可能发生**，不是「很少发生」。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from . import clock

# 号主。不卖，留给运营自己用——它在镜像那边看得到全部内容，也不受份额限制。
OWNER = "owner"

ACTIVE = "active"
RETAINED = "retained"
RELEASED = "released"

# 算占用的两种状态。写成常量而不是在 SQL 里散落字符串，
# 因为「retained 算不算占用」是一条业务规则，它只应该有一个地方说得上话。
HELD = (ACTIVE, RETAINED)


@dataclass(frozen=True)
class Seat:
    """一个人现在坐在哪：哪个号，哪个位子。"""

    account_id: str
    seat: str
    binding_id: str = ""


def seat_on(conn: sqlite3.Connection, entitlement_id: str) -> Seat | None:
    """这张权益坐在哪。保留期内仍然返回原席位——那正是保留的意思。

    退款或保留期结束后返回 None。**调用方必须处理 None**：把它当成
    「没有席位」而不是「席位数是空字符串」，因为空字符串会被写进票据，
    而票据里的空席位号在镜像那边是一条解释不了的记录。
    """
    row = conn.execute(
        f"""SELECT id, account_id, seat FROM seat_bindings
            WHERE entitlement_id=? AND state IN ({','.join('?' * len(HELD))})
            ORDER BY id DESC LIMIT 1""",
        (entitlement_id, *HELD),
    ).fetchone()
    if row is None:
        return None
    return Seat(account_id=str(row["account_id"]), seat=str(row["seat"]),
                binding_id=f"b-{row['id']}")


def bound_seats_on(conn: sqlite3.Connection, account_id: str) -> int:
    """这个号上**真正绑定了的**席位有几个。

    和 `allocate.held_seats_on` 的区别是有意的，两个都要存在：

      * 这里只数绑定（`active` / `retained`）——「车上坐着几个人」，
        后台号池页显示的就是它。
      * `allocate` 那边还要把**待支付订单的占位**算进去——分座时必须算，
        否则两次下单会把同一个位子卖两次。

    一个数给**人看**，一个数给**算法用**。混成一个的话，要么号池页上
    一辆空车显示成坐了人，要么同一个位子被卖两次。
    """
    row = conn.execute(
        f"""SELECT COUNT(*) AS n FROM seat_bindings
            WHERE account_id=? AND state IN ({','.join('?' * len(HELD))})""",
        (account_id, *HELD),
    ).fetchone()
    return int(row["n"]) if row is not None else 0


def seat_of(conn: sqlite3.Connection, entitlement_id: str) -> str | None:
    """只问席位号。给页面用；要发通知的路径请用 `seat_on`。"""
    found = seat_on(conn, entitlement_id)
    return found.seat if found else None


def retain_on(conn: sqlite3.Connection, entitlement_id: str) -> None:
    """权益到期：位子转为保留，还不放出去。"""
    conn.execute(
        "UPDATE seat_bindings SET state=? WHERE entitlement_id=? AND state=?",
        (RETAINED, entitlement_id, ACTIVE),
    )


def release_on(conn: sqlite3.Connection, entitlement_id: str,
               at: int | None = None) -> Seat | None:
    """保留期结束或退款：位子放出来。返回放掉的是哪个号上的哪个位子。

    **返回值要用掉**：镜像那边还记着「这条对话属于这个席位」，位子卖给
    下一个人之前必须让它忘掉（`mirror.released`）。不忘的后果是新乘客
    打开聊天看到陌生人的对话——真机上实测到过。
    """
    at = clock.now() if at is None else at
    found = seat_on(conn, entitlement_id)
    if found is None:
        return None
    conn.execute(
        f"""UPDATE seat_bindings SET state=?, released_at=?
            WHERE entitlement_id=? AND state IN ({','.join('?' * len(HELD))})""",
        (RELEASED, at, entitlement_id, *HELD),
    )
    conn.execute("INSERT OR IGNORE INTO mirror_outbox(binding_id,account_id,seat,created_at) VALUES (?,?,?,?)",
                 (found.binding_id, found.account_id, found.seat, at))
    reclaim_exclusive_on(conn, found.account_id)
    return found


def reclaim_exclusive_on(conn: sqlite3.Connection, account_id: str) -> None:
    """Return exclusive inventory only after the last binding and hold end."""
    # Exclusive inventory can return only after both real bindings and holds end.
    conn.execute("""UPDATE accounts SET exclusive_user=NULL WHERE account_id=?
        AND NOT EXISTS (SELECT 1 FROM seat_bindings WHERE account_id=? AND state IN ('active','retained'))
        AND NOT EXISTS (SELECT 1 FROM orders WHERE hold_account_id=? AND status='pending' AND hold_seat<>'')""",
        (account_id, account_id, account_id))


def revive_on(conn: sqlite3.Connection, entitlement_id: str) -> bool:
    """保留期内续费：把位子从保留转回在用。

    返回是否真的转回了。没转回说明位子已经放掉了，调用方要去拿一个新的——
    这不是错误，是保留期过了。
    """
    cur = conn.execute(
        "UPDATE seat_bindings SET state=? WHERE entitlement_id=? AND state=?",
        (ACTIVE, entitlement_id, RETAINED),
    )
    return cur.rowcount > 0
