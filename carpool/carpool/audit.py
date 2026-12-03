"""审计：管理员的每一次改数据留一行。

## 记「谁、什么时候、动了什么」，不记请求体

请求体里会有密码、凭据、用户的私人内容。审计表的用途是回答「这笔补时是谁做的」
「这个号是谁下线的」，而这两件事都不需要请求体。**记多了只会让这张表本身
变成一个要防泄漏的东西**。

## 保留 30 天

design-v2 08 定的。到期由后台任务删——审计表的增长是线性的，而 30 天足够
回答「上周那次改动是谁做的」。更久的历史在备份里。

## 写审计不该让动作失败

调用点都在写事务里，所以这里只是插一行——它不会失败（没有网络、没有约束）。
但如果哪天它失败了，**动作不该因此回滚**：补时已经做了，而要记的那件事
不能反过来说「因为记不下来所以没做」。这条写在注释里，因为很容易反过来想。
"""

from __future__ import annotations

import sqlite3

from . import clock

# 动作名。写成常量而不是散落的字符串：后台要按它筛选，而拼错一个字母会让
# 一次改动从「查得到」变成「查不到」——那种错没有任何东西会报出来。
GRANT_ADMIN = "admin.grant"
REVOKE_ADMIN = "admin.revoke"
COMPENSATE = "entitlement.compensate"
MOVE_ACCOUNT = "entitlement.move_account"
REFUND = "order.refund"
# 标记/撤销「退款处理中」。和 REFUND 分开是因为它们是**两件不同的事**：
# REFUND 动账（重算、放座），这两条只在页面上给用户看一个进度。
# 审计里要能只筛出「真的退了钱的那些」，所以不能合成一个动作名。
REFUND_CLAIM = "order.refund_claim"
REFUND_UNCLAIM = "order.refund_unclaim"
MARK_PAID = "order.mark_paid"
BAN_USER = "user.ban"
UNBAN_USER = "user.unban"
ACCOUNT_STATE = "pool.state"
ACCOUNT_IMPORT = "pool.import"
HEALTH_PROBE = "health.probe"
SLOT_EXPORT = "slot.export"
OFFER_PRICE = "offer.price"
OFFER_LISTED = "offer.listed"
ANNOUNCE_WRITE = "announcement.write"
OPS_CLOSE = "ops.close"


def record_on(conn: sqlite3.Connection, actor: str, action: str, target: str = "",
              detail: str = "", at: int | None = None) -> None:
    """记一行。`actor` 是管理员的邮箱（人能认出来的那个，不是 user_id）。"""
    at = clock.now() if at is None else at
    conn.execute(
        """INSERT INTO audit_events(actor, action, target, detail, created_at)
           VALUES (?,?,?,?,?)""",
        (actor[:120], action[:60], str(target)[:120], str(detail)[:500], at),
    )


def recent_on(conn: sqlite3.Connection, limit: int = 100,
              action: str = "") -> list[sqlite3.Row]:
    """最近的审计，新的在前。可按动作筛。"""
    if action:
        return conn.execute(
            """SELECT * FROM audit_events WHERE action=?
               ORDER BY id DESC LIMIT ?""",
            (action, limit),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM audit_events ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()


def for_target_on(conn: sqlite3.Connection, target: str,
                  limit: int = 50) -> list[sqlite3.Row]:
    """某个对象（订单 / 用户 / 号）动过什么。用户页和订单页上都要显示它。"""
    return conn.execute(
        """SELECT * FROM audit_events WHERE target=?
           ORDER BY id DESC LIMIT ?""",
        (str(target), limit),
    ).fetchall()


def purge_on(conn: sqlite3.Connection, at: int, keep_days: int = 30) -> int:
    """删掉过期的审计。后台任务调用。"""
    cur = conn.execute("DELETE FROM audit_events WHERE created_at < ?",
                       (at - keep_days * clock.DAY,))
    return cur.rowcount
