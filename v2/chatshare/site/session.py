"""登录态。

**会话编号是不透明随机的，存在库里，不是自签名的令牌。**

老项目用 HMAC 自签名令牌，是因为它把会话状态放在进程内存里，重启就没了。
新系统有 `user_sessions` 表，直接用随机编号更简单也更安全：
撤销就是改一行，不需要密钥轮换，也不需要担心密钥泄漏。

**滑动有效期 30 天**（PRD 第 21 题，按 NIST SP 800-63B 的 AAL1：整体超时不超过
30 天，可以不设空闲超时）。有活动就顺延，连续 30 天没活动才过期。
不做「记住我」勾选框——30 天本身就是默认，多一个选项只会让人犹豫。

`last_seen` 不是每个请求都写。写它要走一次写事务，而每个请求都写会让
整个站的写操作量翻好几倍（方案 6.5：数据库调用不能占流水线）。
改成最多每 5 分钟写一次，代价是「最后活跃时间」有 5 分钟的粒度——
这个粒度够用，它只用来判断要不要过期。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from chatshare import clock, config, ids
from chatshare.db import Db

COOKIE_NAME = "cs_sid"

# 多久写一次 last_seen。见模块开头。
TOUCH_INTERVAL = 300


@dataclass(frozen=True)
class SessionUser:
    user_id: str
    email: str
    sid: str


def _expiry(now: int) -> int:
    return now + config.settings.session_days * clock.DAY


async def create(db: Db, user_id: str, *, user_agent: str = "",
                 ip_digest: str = "") -> tuple[str, int]:
    """开一个会话。返回（会话编号，过期时刻）。"""
    sid = ids.session_id()
    now = clock.now()
    expires_at = _expiry(now)

    def job(conn: sqlite3.Connection) -> None:
        conn.execute(
            """INSERT INTO user_sessions(sid, user_id, user_agent, ip_digest,
                                         created_at, last_seen, expires_at)
               VALUES (?,?,?,?,?,?,?)""",
            (sid, user_id, user_agent[:300], ip_digest, now, now, expires_at),
        )

    await db.run_write(job)
    return sid, expires_at


async def resolve(db: Db, sid: str) -> SessionUser | None:
    """认一个会话。认不出返回 None——**不抛异常**，调用方按「没登录」处理。

    四种认不出：编号不存在、已被撤销、已过期、用户不是 active。
    最后一种让封禁立即生效，不用等会话过期。
    """
    if not sid:
        return None
    now = clock.now()

    def job(conn: sqlite3.Connection) -> tuple[SessionUser, int] | None:
        row = conn.execute(
            """SELECT s.sid, s.user_id, s.last_seen, u.email
               FROM user_sessions s JOIN users u ON u.user_id = s.user_id
               WHERE s.sid = ?
                 AND s.revoked_at IS NULL
                 AND s.expires_at > ?
                 AND u.status = 'active'""",
            (sid, now),
        ).fetchone()
        if row is None:
            return None
        return SessionUser(row["user_id"], row["email"], row["sid"]), row["last_seen"]

    found = await db.run_read(job)
    if found is None:
        return None
    user, last_seen = found

    if now - last_seen >= TOUCH_INTERVAL:
        await _touch(db, sid, now)
    return user


async def _touch(db: Db, sid: str, now: int) -> None:
    def job(conn: sqlite3.Connection) -> None:
        conn.execute("UPDATE user_sessions SET last_seen=?, expires_at=? WHERE sid=?",
                     (now, _expiry(now), sid))

    await db.run_write(job)


async def revoke(db: Db, sid: str, reason: str = "logout", *,
                 user_id: str | None = None) -> int:
    """下线一个会话。返回真的下线了几个。

    `user_id` 给了就**只撤销属于他的那些**。会话编号是界面传上来的
    （账户页的「下线这台设备」），不校验归属的话，任何一个登录用户都能拿一个
    编号去下线别人的会话。编号是随机的、猜不到，但访问控制不该靠「猜不到」——
    这是零成本的收口。
    """
    now = clock.now()

    def job(conn: sqlite3.Connection) -> int:
        clause = "sid=? AND revoked_at IS NULL"
        args: list[object] = [now, reason, sid]
        if user_id is not None:
            clause += " AND user_id=?"
            args.append(user_id)
        cur = conn.execute(
            f"UPDATE user_sessions SET revoked_at=?, revoked_reason=? WHERE {clause}", args)
        return cur.rowcount

    return await db.run_write(job)


async def revoke_all(db: Db, user_id: str, reason: str) -> int:
    """把这个用户的全部会话下线。

    改密码、重置密码、封禁都走它。老项目靠令牌里的密码版本号达到同样效果，
    这里直接撤销——库里已经有会话表，不需要再在令牌里多带一个字段。
    """
    now = clock.now()

    def job(conn: sqlite3.Connection) -> int:
        cur = conn.execute(
            "UPDATE user_sessions SET revoked_at=?, revoked_reason=? "
            "WHERE user_id=? AND revoked_at IS NULL",
            (now, reason, user_id),
        )
        return cur.rowcount

    return await db.run_write(job)


async def list_active(db: Db, user_id: str, *, limit: int = 20) -> list[sqlite3.Row]:
    """当前在线的设备。PRD 第 24 题说异地验证不做，但让用户能看见自己的登录
    记录是另一回事——发现异常时至少能自己下线。"""
    def job(conn: sqlite3.Connection) -> list[sqlite3.Row]:
        return list(conn.execute(
            """SELECT sid, user_agent, ip_digest, created_at, last_seen
               FROM user_sessions
               WHERE user_id=? AND revoked_at IS NULL AND expires_at > ?
               ORDER BY last_seen DESC LIMIT ?""",
            (user_id, clock.now(), limit),
        ).fetchall())

    return await db.run_read(job)


async def purge_expired(db: Db, *, keep_days: int = 30) -> int:
    """清掉早就过期的会话行。后台任务调用。

    保留一段时间再删，是为了让「最近登录记录」还能查到——刚过期就删掉，
    用户回来时会看到一片空白，反而像是被清过。
    """
    cutoff = clock.now() - keep_days * clock.DAY

    def job(conn: sqlite3.Connection) -> int:
        cur = conn.execute(
            "DELETE FROM user_sessions WHERE expires_at < ? OR "
            "(revoked_at IS NOT NULL AND revoked_at < ?)",
            (cutoff, cutoff),
        )
        return cur.rowcount

    return await db.run_write(job)
