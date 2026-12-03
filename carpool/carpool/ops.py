"""待人工处理的事：把钱和座位之间对不上的地方集中起来。

## 为什么要有这张表，而不是只写日志

有三类事情**自动化处理不了，而且必须有人看**：

  * 回调里的金额和订单对不上（钱可能真收了，但不像这一笔）；
  * 同一笔渠道流水被用来激活第二张订单（渠道侧对账错乱，或者有人在试）；
  * 订单已经关单之后钱到了，而这时没有空位可以兑现。

它们共同的特点是：**用户的钱可能已经出去了**。写一行日志等于没有处理——
日志会被轮转、会被淹、没人值班时没人读。所以它们进库，进一个后台会显示
「有几件事等着人看」的地方（里程碑 7）。

## 只记事实，不记判断

`detail` 里写的是**原始事实**（金额、流水号、订单号），不是「疑似攻击」这种
结论。看的人需要自己判断，而一个把结论写死的记录会让人跳过原始事实。

## 不给用户看

这张表是内部的。用户在订单页上看到的仍然是「待支付」——因为我们**没有
确认那笔钱**。把他引导到「你付过了，等我们处理」会更糟：他可能付了两次。
"""
from __future__ import annotations

import sqlite3

from . import clock

# 种类。写成常量而不是散落的字符串：后台要按它分类显示，而拼错一个字母
# 会让一件事从「有人看」变成「没人看」。
AMOUNT_MISMATCH = "amount_mismatch"
TXN_REPLAY = "txn_replay"
LATE_PAYMENT_NO_SEAT = "late_payment_no_seat"
UNKNOWN_ORDER = "unknown_order"
CALLBACK_REFUSED = "callback_refused"
# 号的会话过期了，要重新收割。这一条由 `fleet_health --pause-dead` 记。
# 它和上面几条的区别是：上面几条都是**钱**的事，这一条是**号还能不能用**的事——
# 而它的后果是一样的：用户付了钱进不去。
ACCOUNT_DEAD = "account_dead"
# 迁移带过来的注销申请：V2 有一个 V3 没有的状态（`pending_deletion`），而
# 「什么时候真的删掉他」是对那个人有承诺的事——V2 那边没有一列记着那个日期，
# 所以不猜，挂一条待办让人去把日期填上（`deletion_requests`）。
V2_PENDING_DELETION = "v2_pending_deletion"


def enqueue_on(conn: sqlite3.Connection, kind: str, ref: str = "", detail: str = "",
               at: int | None = None) -> int:
    """记一件要人看的事。**同一件事可以重复出现**（回调会重投）。

    所以不去重：重复的条目本身是信息——「它重投了 40 次」和「它出现了一次」
    是两个不同的故事。人在后台看到的第一条边上会有计数。
    """
    at = clock.now() if at is None else at
    cur = conn.execute(
        """INSERT INTO ops_queue(kind, ref, detail, state, created_at)
           VALUES (?,?,?,'open',?)""",
        (kind[:40], str(ref)[:64], str(detail)[:500], at),
    )
    return int(cur.lastrowid or 0)


def open_on(conn: sqlite3.Connection, limit: int = 100) -> list[sqlite3.Row]:
    """还没处理的事，最新的在前。后台用。"""
    return conn.execute(
        """SELECT * FROM ops_queue WHERE state='open'
           ORDER BY created_at DESC LIMIT ?""",
        (limit,),
    ).fetchall()


def close_on(conn: sqlite3.Connection, entry_id: int, operator: str,
             state: str = "done", at: int | None = None) -> None:
    """人处理完了。`state` 只允许 done / ignored——见迁移 0002 的 CHECK。"""
    at = clock.now() if at is None else at
    conn.execute(
        """UPDATE ops_queue SET state=?, closed_at=?, closed_by=?
           WHERE id=? AND state='open'""",
        (state, at, operator[:60], int(entry_id)),
    )
