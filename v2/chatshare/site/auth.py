"""注册、登录、验证邮箱、找回密码。

PRD 第 17 题：邮箱加密码，验证邮箱即可；密码不设强度要求。
PRD 第 21 题：登录保持 30 天（见 `session.py`）。
PRD 第 22 题：忘记密码走邮箱自助，不需要人工客服。
PRD 第 57 题：验证邮箱后自动发放 10 次 Plus 体验，不需要用户去领。

**不做失败锁定和异地验证**（PRD 第 24 题已确认）。这是一个已知的取舍：
登录接口因此没有在线撞库的阻力，靠的是密码本身的强度和上游账号的额度上限。
如果将来出现撞库迹象，这里是第一处要加限制的地方。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from chatshare import clock, config, ids
from chatshare.commerce import credits
from chatshare.db import Db
from chatshare.errors import Conflict, Denied, NotFound
from chatshare.site import mailer, passwords, session

# 验证信 24 小时有效；重置信 1 小时——重置信能改密码，有效期要短得多。
VERIFY_TTL = 24 * 3600
RESET_TTL = 3600


@dataclass(frozen=True)
class LoginResult:
    user_id: str
    sid: str
    expires_at: int


# ---------------------------------------------------------------- 注册

async def register(db: Db, email: str, password: str) -> str:
    """建号并发出验证信。返回 user_id。

    邮箱已存在时抛 `Conflict`。这里如实说明——注册表单必须告诉用户
    「这个邮箱已经注册过」，否则他找不回自己的账号。
    """
    if problem := passwords.email_problem(email):
        raise Denied(problem)
    if problem := passwords.password_problem(password):
        raise Denied(problem)

    normalized = passwords.normalize_email(email)
    user_id = ids.user_id()
    now = clock.now()

    def job(conn: sqlite3.Connection) -> None:
        exists = conn.execute("SELECT 1 FROM users WHERE email=?", (normalized,)).fetchone()
        if exists is not None:
            raise Conflict("这个邮箱已经注册过了，可以直接登录。")
        conn.execute(
            """INSERT INTO users(user_id, email, password_hash, status, created_at)
               VALUES (?,?,?, 'active', ?)""",
            (user_id, normalized, passwords.hash_password(password), now),
        )

    await db.run_write(job)
    await issue_verify(db, user_id, normalized)
    return user_id


async def issue_verify(db: Db, user_id: str, email: str) -> str:
    """发一封验证信。返回令牌（测试用；生产上不进日志）。"""
    token = ids.token()
    now = clock.now()

    def job(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO email_tokens(token, user_id, kind, expires_at) VALUES (?,?,?,?)",
            (token, user_id, "verify", now + VERIFY_TTL),
        )

    await db.run_write(job)
    link = f"{config.settings.site_origin}/verify?token={token}"
    await mailer.send_verify(email, link)
    return token


async def verify_email(db: Db, token: str) -> str:
    """验证邮箱，并发放 10 次体验。返回 user_id。

    同一封信念两次只发一次——靠 `credit_entries` 上的唯一约束，不靠这里的判断。
    """
    def job(conn: sqlite3.Connection) -> str:
        row = conn.execute(
            "SELECT user_id, expires_at, used_at FROM email_tokens "
            "WHERE token=? AND kind='verify'",
            (token,),
        ).fetchone()
        if row is None:
            raise NotFound("验证链接无效。")
        if row["used_at"] is not None:
            raise Conflict("这个链接已经用过了。")
        if row["expires_at"] <= clock.now():
            raise Denied("验证链接已过期，请重新发送。")
        conn.execute("UPDATE email_tokens SET used_at=? WHERE token=?",
                     (clock.now(), token))
        return row["user_id"]

    user_id = await db.run_write(job)
    await credits.signup_grant(db, user_id, now=clock.now())
    return user_id


# ---------------------------------------------------------------- 登录

async def login(db: Db, email: str, password: str, *, user_agent: str = "",
                ip_digest: str = "") -> LoginResult:
    """登录。失败一律回同一句话，不区分「没这个邮箱」和「密码不对」——
    区分开就等于送出一个查号器。"""
    normalized = passwords.normalize_email(email)

    def job(conn: sqlite3.Connection) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT user_id, password_hash, status, pw_version FROM users WHERE email=?",
            (normalized,),
        ).fetchone()

    row = await db.run_read(job)
    ok = row is not None and passwords.verify_password(password, row["password_hash"])
    if row is not None and row["status"] != "active":
        ok = False

    await _record_login(db, normalized, ok, user_agent, ip_digest)
    if not ok:
        raise Denied("邮箱或密码不正确。")

    if passwords.needs_rehash(row["password_hash"]):
        await _upgrade_hash(db, row["user_id"], password)

    sid, expires_at = await session.create(db, row["user_id"], user_agent=user_agent,
                                           ip_digest=ip_digest)
    return LoginResult(row["user_id"], sid, expires_at)


async def _record_login(db: Db, email: str, ok: bool, user_agent: str,
                        ip_digest: str) -> None:
    """成功和失败都记（PRD 第 84 题）。只记摘要，不记明文 IP。"""
    def job(conn: sqlite3.Connection) -> None:
        conn.execute(
            """INSERT INTO login_events(email, ok, reason, user_agent, ip_digest, at)
               VALUES (?,?,?,?,?,?)""",
            (email, 1 if ok else 0, "" if ok else "密码或账号不符",
             user_agent[:300], ip_digest, clock.now()),
        )

    await db.run_write(job)


async def _upgrade_hash(db: Db, user_id: str, password: str) -> None:
    """把旧迭代数的散列升级。时机只能是「用户刚证明他知道密码」这一刻。"""
    fresh = passwords.hash_password(password)

    def job(conn: sqlite3.Connection) -> None:
        conn.execute("UPDATE users SET password_hash=? WHERE user_id=?", (fresh, user_id))

    await db.run_write(job)


async def logout(db: Db, sid: str) -> None:
    await session.revoke(db, sid, "logout")


# ---------------------------------------------------------------- 找回密码

async def request_reset(db: Db, email: str) -> None:
    """发重置信。

    **无论邮箱存不存在都返回成功**——否则这个接口就成了「这个邮箱注册没有」的
    查询器。用户没收到信时会以为是邮箱写错了，这是可接受的代价。
    """
    normalized = passwords.normalize_email(email)

    def job(conn: sqlite3.Connection) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT user_id, status FROM users WHERE email=?", (normalized,)).fetchone()

    row = await db.run_read(job)
    if row is None or row["status"] != "active":
        return

    token = ids.token()
    now = clock.now()

    def insert(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO email_tokens(token, user_id, kind, expires_at) VALUES (?,?,?,?)",
            (token, row["user_id"], "reset", now + RESET_TTL),
        )

    await db.run_write(insert)
    link = f"{config.settings.site_origin}/reset?token={token}"
    await mailer.send_reset(normalized, link)


async def reset_password(db: Db, token: str, new_password: str) -> str:
    """用重置令牌改密码。改完把这个用户的全部会话下线。"""
    if problem := passwords.password_problem(new_password):
        raise Denied(problem)

    def job(conn: sqlite3.Connection) -> str:
        row = conn.execute(
            "SELECT user_id, expires_at, used_at FROM email_tokens "
            "WHERE token=? AND kind='reset'",
            (token,),
        ).fetchone()
        if row is None:
            raise NotFound("重置链接无效。")
        if row["used_at"] is not None:
            raise Conflict("这个链接已经用过了。")
        if row["expires_at"] <= clock.now():
            raise Denied("重置链接已过期，请重新申请。")

        now = clock.now()
        conn.execute("UPDATE email_tokens SET used_at=? WHERE token=?", (now, token))
        conn.execute(
            "UPDATE users SET password_hash=?, pw_version=pw_version+1 WHERE user_id=?",
            (passwords.hash_password(new_password), row["user_id"]),
        )
        return row["user_id"]

    user_id = await db.run_write(job)
    await session.revoke_all(db, user_id, "password_reset")
    return user_id


async def change_password(db: Db, user_id: str, old_password: str,
                          new_password: str) -> None:
    """改密码。PRD 第 79 题：这类敏感操作要求重新输入密码。"""
    if problem := passwords.password_problem(new_password):
        raise Denied(problem)

    def job(conn: sqlite3.Connection) -> str:
        row = conn.execute("SELECT password_hash FROM users WHERE user_id=?",
                           (user_id,)).fetchone()
        if row is None:
            raise NotFound("账号不存在。")
        return row["password_hash"]

    stored = await db.run_read(job)
    if not passwords.verify_password(old_password, stored):
        raise Denied("当前密码不正确。")

    def update(conn: sqlite3.Connection) -> None:
        conn.execute(
            "UPDATE users SET password_hash=?, pw_version=pw_version+1 WHERE user_id=?",
            (passwords.hash_password(new_password), user_id),
        )

    await db.run_write(update)
    await session.revoke_all(db, user_id, "password_change")


# ---------------------------------------------------------------- 注销

async def request_deletion(db: Db, user_id: str) -> None:
    """申请注销。真删不是立刻的——PRD 要求注销后订单与权益还能核对一段时间。"""
    def job(conn: sqlite3.Connection) -> None:
        conn.execute("UPDATE users SET status='pending_deletion' WHERE user_id=?",
                     (user_id,))

    await db.run_write(job)
    await session.revoke_all(db, user_id, "account_deletion")


async def cancel_deletion(db: Db, user_id: str) -> None:
    def job(conn: sqlite3.Connection) -> None:
        conn.execute("UPDATE users SET status='active' WHERE user_id=? AND status='pending_deletion'",
                     (user_id,))

    await db.run_write(job)
