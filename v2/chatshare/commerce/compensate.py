"""补时（方案 5.3）。

每次一行，永久保留。补时直接推后到期时间，但**不直接改一个看不见的数**：
ends_at 变了，compensations 里一定有一行说明是谁、为什么、加了多少秒。
"""
from __future__ import annotations

import sqlite3

from chatshare import clock, config
from chatshare.db import Db, rows
from chatshare.errors import NotFound

REASONS = ("fault", "site_incident", "upstream_outage", "manual")


def apply_on(conn: sqlite3.Connection, entitlement_id: str, seconds: int, *,
             reason: str, detail: str = "", actor: str = "system", now: int) -> int:
    """加时并留痕。返回补时行的 id。调用方必须已经在一个写事务里。"""
    row = conn.execute("SELECT ends_at FROM entitlements WHERE entitlement_id=?",
                       (entitlement_id,)).fetchone()
    if row is None:
        raise NotFound(f"权益不存在: {entitlement_id}")
    ends_at = int(row["ends_at"]) + seconds
    # 保留期跟着到期时间走，否则补时后会出现「已过期但立刻退出保留期」。
    conn.execute(
        "UPDATE entitlements SET ends_at=?, retained_until=? WHERE entitlement_id=?",
        (ends_at, ends_at + config.settings.retention_days * clock.DAY, entitlement_id),
    )
    cursor = conn.execute(
        "INSERT INTO compensations(entitlement_id, seconds, reason, detail, actor, at)"
        " VALUES (?,?,?,?,?,?)",
        (entitlement_id, seconds, reason, detail, actor, now),
    )
    return int(cursor.lastrowid)


async def compensate(db: Db, entitlement_id: str, seconds: int, *, reason: str,
                     detail: str = "", actor: str = "system", now: int) -> int:
    """补时必须写清原因（fault / site_incident / upstream_outage / manual）。"""
    if reason not in REASONS:
        raise ValueError(f"补时原因不在名单里: {reason}")
    return await db.run_write(lambda conn: apply_on(
        conn, entitlement_id, seconds, reason=reason, detail=detail, actor=actor, now=now))


async def history(db: Db, entitlement_id: str) -> list[sqlite3.Row]:
    """这张月票上盖过的所有延期章。"""
    return await db.run_read(lambda conn: rows(conn.execute(
        "SELECT * FROM compensations WHERE entitlement_id=? ORDER BY id", (entitlement_id,))))
