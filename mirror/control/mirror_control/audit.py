"""镜像控制操作审计；与状态修改在同一事务内写入，不记录凭据或请求正文。

运行时保留策略由 observability.rollup.RETENTION 统一管理。
"""
from __future__ import annotations

import sqlite3

from . import clock

ACCOUNT_STATE = "pool.state"
SLOT_EXPORT = "slot.export"


def record_on(conn: sqlite3.Connection, actor: str, action: str, target: str = "",
              detail: str = "", at: int | None = None) -> None:
    """记一行。`actor` 是管理员、接入方或内部执行器标识。"""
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
    """查询账号、槽位或授权对象的操作记录。"""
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
