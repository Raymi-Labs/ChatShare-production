from __future__ import annotations

import sqlite3

from . import audit, clock, ids


def set_account_state_on(conn: sqlite3.Connection, account_id: str, state: str,
                         actor: str, at: int | None = None) -> None:
    """在用 / 停用 / 下线。

    **停用立刻生效，不需要重启**：镜像每次取凭据都重新问一次
    （`accounts.credentials_for_on` 只答 active 的号），所以这个号上的乘客
    在 TTL 内被拒。
    """
    if state not in ("active", "paused", "off"):
        raise ValueError(state)
    conn.execute("UPDATE accounts SET status=? WHERE account_id=?", (state, account_id))
    audit.record_on(conn, actor, audit.ACCOUNT_STATE, account_id, state, at)


def add_egress_on(conn: sqlite3.Connection, url: str, label: str, max_accounts: int,
                  actor: str, at: int | None = None) -> str:
    """加一个出口。`egress_id` 自己生成——运营手上没有它的名字。"""
    egress_id = "g_" + ids.compensation()[2:]
    at = clock.now() if at is None else at
    conn.execute(
        """INSERT INTO egress(egress_id, url, label, max_accounts, state, created_at)
           VALUES (?,?,?,?, 'active', ?)""",
        (egress_id, url.strip(), label.strip()[:80], max(1, int(max_accounts)), at),
    )
    audit.record_on(conn, actor, audit.ACCOUNT_STATE, egress_id, "新建出口", at)
    return egress_id
