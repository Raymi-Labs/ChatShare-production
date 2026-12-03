"""席位（方案 2.4）。

追加式：一次绑定写一行，旧行永不删除，只改状态。
「现在坐在哪个号上」= state='active' 的那一行；号主是谁由
entitlements.home_account_id 记，换号不改它。

三态：active（在用）/ retained（保留期内，号没卖给别人）/ released（已释放）。
"""
from __future__ import annotations

import sqlite3

from chatshare.db import Db, rows


def current_on(conn: sqlite3.Connection, entitlement_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM seats WHERE entitlement_id=? AND state IN ('active','retained')"
        " ORDER BY id DESC LIMIT 1", (entitlement_id,)).fetchone()


def current_account_on(conn: sqlite3.Connection, entitlement_id: str) -> str | None:
    row = current_on(conn, entitlement_id)
    return None if row is None else str(row["account_id"])


def occupied_on(conn: sqlite3.Connection, account_id: str) -> int:
    """这个号上有几个付费席位。售罄判断只看它，不看试用（方案 2.4）。"""
    return int(conn.execute(
        "SELECT COUNT(*) FROM seats WHERE account_id=? AND state='active'",
        (account_id,)).fetchone()[0])


def _drop_current(conn: sqlite3.Connection, entitlement_id: str, now: int) -> int | None:
    """把当前席位收掉，返回它的 id（给新行当 prev_seat_id）。"""
    row = current_on(conn, entitlement_id)
    if row is None:
        return None
    conn.execute("UPDATE seats SET state='released', released_at=? WHERE id=?", (now, row["id"]))
    return int(row["id"])


def bind_on(conn: sqlite3.Connection, entitlement_id: str, account_id: str, *,
            reason: str, now: int) -> int:
    """把席位绑到 account_id。已经绑在同一个号上就不写新行。"""
    row = current_on(conn, entitlement_id)
    if row is not None and row["account_id"] == account_id and row["state"] == "active":
        return int(row["id"])
    previous = _drop_current(conn, entitlement_id, now)
    cursor = conn.execute(
        "INSERT INTO seats(entitlement_id, account_id, state, reason, prev_seat_id, assigned_at)"
        " VALUES (?,?,'active',?,?,?)",
        (entitlement_id, account_id, reason, previous, now),
    )
    return int(cursor.lastrowid)


def retain_on(conn: sqlite3.Connection, entitlement_id: str, now: int) -> None:
    """进入保留期：号先留着，保留期内续费可以坐回来（PRICING.md）。"""
    conn.execute(
        "UPDATE seats SET state='retained' WHERE entitlement_id=? AND state='active'",
        (entitlement_id,))


def release_on(conn: sqlite3.Connection, entitlement_id: str, now: int) -> None:
    """保留期结束：释放，不再承诺恢复旧记录。"""
    conn.execute(
        "UPDATE seats SET state='released', released_at=? WHERE entitlement_id=?"
        " AND state IN ('active','retained')",
        (now, entitlement_id))


async def current(db: Db, entitlement_id: str) -> sqlite3.Row | None:
    return await db.run_read(lambda conn: current_on(conn, entitlement_id))


async def occupied(db: Db, account_id: str) -> int:
    return await db.run_read(lambda conn: occupied_on(conn, account_id))


async def history(db: Db, entitlement_id: str) -> list[sqlite3.Row]:
    """这张月票坐过的所有座位，新的在前。换号的历史在这里，不在权益上。"""
    return await db.run_read(lambda conn: rows(conn.execute(
        "SELECT * FROM seats WHERE entitlement_id=? ORDER BY id DESC", (entitlement_id,))))


async def bind(db: Db, entitlement_id: str, account_id: str, *, reason: str = "assign",
               now: int) -> int:
    return await db.run_write(
        lambda conn: bind_on(conn, entitlement_id, account_id, reason=reason, now=now))


async def swap(db: Db, entitlement_id: str, to_account_id: str, *, reason: str, now: int) -> int:
    """换号：新增一行，旧行标 released（方案 2.4）。"""
    return await db.run_write(
        lambda conn: bind_on(conn, entitlement_id, to_account_id, reason=reason, now=now))
