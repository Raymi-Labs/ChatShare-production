"""注销：等待期、邮件撤销，以及等待期到了之后真正抹掉。

## 为什么要等，而不是立刻删

「立刻删」有两个代价，其中一个我们承担不起：

  * **误操作不可挽回。** 用户点错了、被钓鱼页面骗着点了一下，账号当场就没了。
  * **席位会被立刻放出去。** 座位上的人一走，下一个买家就可能进来，
    而那批对话还留在那个号上（归属是镜像记的）。等待期让「刚放出去就被买了」
    这件事来不及发生——放座发生在等待期结束的那一刻，不是申请的那一刻。

等待期里**账号立刻就不能用了**（所有会话吊销、票据作废），所以撤销的意义不是
「继续用」，而是「别把订单和对话弄丢」。这个区别写在这里，是因为
「提交了注销还能进聊天」看起来像 bug，而它是设计。

## 等待期天数沿用老代码的公式

`min(max(付费天数 // 7, 7), 15)`（`v2/.../utils/account_security.py`）。
买得越多，牵扯越多，给越长的时间反悔；但下限 7 天、上限 15 天，
不让一个人等一个月才真的删掉。

## 令牌只存摘要

撤销链接就是「拿到就等于你」的东西——它有 7 到 15 天有效期，
比任何一封邮件里的令牌都活得久。所以库里存的是摘要（`ids.digest`），
库被拖走也拿不到能用的链接。

## 令牌是**覆盖**，不是新增

用户申请两次，只有最后那封信能用。这和 `tokens.issue_on` 对验证邮件的做法
一样，理由也一样：一封躺在收件箱里的旧信不该还能操作他的账号。
"""

from __future__ import annotations

import sqlite3

from . import clock, entitlements, ids, seats
from .db import one

# 公式的三个数，各自有名字——它们是可以被单独质疑的东西。
PER_DAYS = 7
WAIT_MIN_DAYS = 7
WAIT_MAX_DAYS = 15

# 注销之后邮箱改成什么。用一个**永远收不到信**的域，而不是删除这一行：
# 订单要留着（对账要用），而 `orders.user_id` 指着用户行。
DELETED_EMAIL_DOMAIN = "deleted.invalid"

# 抹掉之后的密码哈希。它不是任何密码的哈希，所以谁都登不进来。
ERASED_HASH = "!"


def wait_days(paid_days: int) -> int:
    """付费天数 → 等待天数。见模块文档。"""
    return min(max(int(paid_days) // PER_DAYS, WAIT_MIN_DAYS), WAIT_MAX_DAYS)


def paid_days_on(conn: sqlite3.Connection, user_id: str) -> int:
    """这个用户一共买了多少天。退过款的不算——那笔钱已经还给他了。"""
    row = one(
        conn,
        """SELECT COALESCE(SUM(days), 0) AS days FROM orders
           WHERE user_id=? AND status='paid' AND refunded_at=0""",
        user_id,
    )
    return int(row["days"]) if row is not None else 0


def request_on(conn: sqlite3.Connection, user_id: str, at: int) -> tuple[str, int]:
    """提一个注销申请，返回 `(撤销令牌, 到期时刻)`。**令牌是明文，只返回一次。**

    覆盖上一次申请（见模块文档）：重新申请时把 `cancelled_at` 清回 0，
    否则一个撤销过的申请会把新申请一直当成「已撤销」。
    """
    token = ids.token()
    due_at = at + wait_days(paid_days_on(conn, user_id)) * clock.DAY
    conn.execute(
        """INSERT INTO deletion_requests(user_id, token_hash, due_at,
                                         created_at, cancelled_at)
           VALUES (?,?,?,?,0)
           ON CONFLICT(user_id) DO UPDATE SET
               token_hash=excluded.token_hash, due_at=excluded.due_at,
               created_at=excluded.created_at, cancelled_at=0""",
        (user_id, ids.digest(token), due_at, at),
    )
    return token, due_at


def pending_on(conn: sqlite3.Connection, user_id: str) -> sqlite3.Row | None:
    """还没撤销的申请。账户页要显示「你有一个还没生效的注销」。"""
    return one(
        conn,
        """SELECT * FROM deletion_requests
           WHERE user_id=? AND cancelled_at=0""",
        user_id,
    )


def cancel_on(conn: sqlite3.Connection, token: str, at: int) -> str | None:
    """凭令牌撤销，返回 `user_id`；令牌不认识时返回 None。

    **撤销两次是幂等的**（第二次返回同一个 user_id）：那封信可能被点两次，
    也可能被邮件客户端预取一次——两种情况都不该让第二次点的人看到「链接无效」，
    而他刚刚正是为了安全才点的。
    """
    if not token:
        return None
    row = one(conn, "SELECT user_id, cancelled_at FROM deletion_requests WHERE token_hash=?",
              ids.digest(token))
    if row is None:
        return None
    user_id = str(row["user_id"])
    if not row["cancelled_at"]:
        conn.execute("UPDATE deletion_requests SET cancelled_at=? WHERE user_id=?",
                     (at, user_id))
    return user_id


def cancel_for_user_on(conn: sqlite3.Connection, user_id: str, at: int) -> bool:
    """按登录态撤销（账户页上那个按钮）。没申请过就什么都不做。

    走这条路的是**已经登录的人**，所以不需要令牌——他证明过自己是谁了。
    令牌那条路（`cancel_on`）是给登不进来的人的（账号可能已经走到最后一步）。
    """
    cur = conn.execute(
        "UPDATE deletion_requests SET cancelled_at=? WHERE user_id=? AND cancelled_at=0",
        (at, user_id),
    )
    return cur.rowcount > 0


def due_on(conn: sqlite3.Connection, at: int) -> tuple[int, list[seats.Seat]]:
    """等到期了，就真的抹掉。返回 `(处理了几个人, 放掉的席位)`。后台任务调用。

    四件事一起做，顺序不能反：

      1. **席位放掉**（并收集起来给调用方去通知镜像——放座必须让镜像忘掉
         这个席位上的内容，否则下一个人买进来会看到上一个的对话）；
      2. 会话吊销；
      3. 权益作废；
      4. 身份抹掉（邮箱、密码）。

    先放座再抹身份，是因为放座那一步靠 `entitlements.user_id` 找到这张票。
    抹掉的是邮箱和密码，`user_id` 本身留着——订单、席位绑定、审计都指着它。
    """
    rows = conn.execute(
        """SELECT user_id FROM deletion_requests
           WHERE cancelled_at=0 AND due_at<=?""",
        (at,),
    ).fetchall()

    freed: list[seats.Seat] = []
    for row in rows:
        user_id = str(row["user_id"])
        for ent in entitlements.of_user_on(conn, user_id):
            found = seats.release_on(conn, ent.entitlement_id, at=at)
            if found is not None:
                freed.append(found)
            conn.execute("UPDATE entitlements SET state=? WHERE entitlement_id=?",
                         (entitlements.REVOKED, ent.entitlement_id))
        # 会话、登录态一起清掉。**这一步在身份抹掉之前**：之后按 email 就找不到了。
        conn.execute("UPDATE sessions SET revoked_at=?, revoked_reason='account-deleted' "
                     "WHERE user_id=? AND revoked_at=0", (at, user_id))
        conn.execute(
            """UPDATE users SET email=?, password_hash=?, deleted_at=?
               WHERE user_id=? AND deleted_at=0""",
            (f"{user_id}@{DELETED_EMAIL_DOMAIN}", ERASED_HASH, at, user_id),
        )
        # 撤销令牌作废：账号已经没了，那封信再点也不该有什么可撤销的。
        conn.execute("UPDATE deletion_requests SET cancelled_at=? WHERE user_id=?",
                     (at, user_id))
    return len(rows), freed
