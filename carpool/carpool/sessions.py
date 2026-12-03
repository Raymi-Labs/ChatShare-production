"""登录会话。

## 会话是库里的一行，不是签名令牌

代价是每个请求一次查询。换来的是**吊销只需要写一行**：改密码、封号、
用户点「退出其他设备」，都是一个 UPDATE，不需要密钥轮换，
也不需要维护一张「已失效的令牌」黑名单（那张表只会越来越大，
而且它存在的唯一目的就是弥补签名令牌不能吊销这个缺陷）。

## 30 天滑动

有活动就往后推，30 天没活动过期。依据是 NIST SP 800-63B 的 AAL1：
整体超时建议不超过 30 天，可以不设空闲超时。这个账户只涉及聊天使用权和订单，
不存余额，按 AAL1 处理是合适的。

旧系统是固定 8 小时，而且活动只更新「最后活跃时间」不延长有效期——
用户基本上每天都要重新登录一次。

**不做「记住我」勾选框**：30 天本身就是默认，多一个选项只会让人犹豫。

## 写入节流

每个请求都更新 `last_seen` 等于每个请求一次写事务，而写是串行的——
一个人刷页面会让所有人排队。所以 5 分钟内最多写一次。
代价是「最后活跃时间」最多差 5 分钟，而这个字段是给人看的，不是用来判定的。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from . import clock, ids
from .db import one

COOKIE = "cs_sid"

# 30 天滑动。
SESSION_DAYS = 30

# `last_seen` 的写入节流。见模块文档。
TOUCH_SECONDS = 5 * clock.MINUTE


@dataclass(frozen=True)
class Session:
    sid: str
    user_id: str
    email: str
    verified: bool


def create_on(conn: sqlite3.Connection, user_id: str, user_agent: str,
              ip_digest: str, at: int) -> str:
    sid = ids.session()
    conn.execute(
        """INSERT INTO sessions(sid, user_id, user_agent, ip_digest,
                                created_at, last_seen, expires_at)
           VALUES (?,?,?,?,?,?,?)""",
        (sid, user_id, user_agent[:200], ip_digest, at, at,
         at + SESSION_DAYS * clock.DAY),
    )
    return sid


def resolve_on(conn: sqlite3.Connection, sid: str, at: int) -> Session | None:
    """这个 cookie 是谁。失效的一律返回 None。

    一次 JOIN 同时拿到用户状态——**封号要立刻生效**，所以不能只看会话行。
    如果分两次查，就会有一个窗口期：会话还在、用户已经被封。

    失败不区分原因（不存在/已吊销/已过期/被封）：对调用方来说都是「请登录」，
    而区分开只是告诉试探者哪一步对了。
    """
    # `u.deleted_at = 0` 在同一条 WHERE 里，不另做一次查询：注销之后残留的
    # 会话行（注销那一刻正在写的那一行）必须在**同一次**判定里就被挡掉。
    row = one(conn, """
        SELECT s.sid, s.user_id, s.expires_at, s.last_seen,
               u.email, u.status, u.verified_at
        FROM sessions s JOIN users u ON u.user_id = s.user_id
        WHERE s.sid = ? AND s.revoked_at = 0 AND u.deleted_at = 0
    """, sid)
    if row is None or row["expires_at"] <= at or row["status"] != "active":
        return None

    # 滑动续期 + 写入节流。
    if at - row["last_seen"] >= TOUCH_SECONDS:
        conn.execute(
            "UPDATE sessions SET last_seen=?, expires_at=? WHERE sid=?",
            (at, at + SESSION_DAYS * clock.DAY, sid),
        )
    return Session(sid=row["sid"], user_id=row["user_id"], email=row["email"],
                   verified=row["verified_at"] > 0)


def revoke_on(conn: sqlite3.Connection, sid: str, user_id: str, at: int,
              reason: str = "logout") -> None:
    """吊销一个会话。

    **带上 `user_id` 做条件**：没有它，知道别人 sid 的人就能把别人踢下线。
    sid 本来是秘密，但「它是秘密」不该是唯一的防线。
    """
    conn.execute(
        """UPDATE sessions SET revoked_at=?, revoked_reason=?
           WHERE sid=? AND user_id=? AND revoked_at=0""",
        (at, reason, sid, user_id),
    )


def revoke_all_on(conn: sqlite3.Connection, user_id: str, at: int,
                  reason: str) -> int:
    """吊销这个用户的全部会话，返回踢掉几个。

    改密码、重置密码、封号都要调它。这是「改密码会让所有设备下线」
    这条承诺的实现——而那条承诺是用户用来止损的手段。
    """
    conn.execute("UPDATE users SET auth_version=auth_version+1 WHERE user_id=?", (user_id,))
    cur = conn.execute(
        """UPDATE sessions SET revoked_at=?, revoked_reason=?
           WHERE user_id=? AND revoked_at=0""",
        (at, reason, user_id),
    )
    return cur.rowcount


def devices_of_on(conn: sqlite3.Connection, user_id: str,
                  at: int) -> list[sqlite3.Row]:
    """这个用户还活着的会话，账户页列出来给他自己看。"""
    return conn.execute(
        """SELECT sid, user_agent, created_at, last_seen FROM sessions
           WHERE user_id=? AND revoked_at=0 AND expires_at>?
           ORDER BY last_seen DESC""",
        (user_id, at),
    ).fetchall()


def purge_on(conn: sqlite3.Connection, at: int, keep_days: int = 30) -> int:
    """删掉过期很久的会话行。后台任务调用。

    留 30 天是为了账户页的「最近登录」还能看到它们；
    再久就只是占地方了。
    """
    cur = conn.execute(
        "DELETE FROM sessions WHERE expires_at < ?",
        (at - keep_days * clock.DAY,),
    )
    return cur.rowcount
