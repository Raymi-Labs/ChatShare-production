"""管理员登录：另一张表、另一族会话。

## 和乘客登录完全分开

乘客会话是 `cs_sid`（`sessions.py`），管理员会话是 `admin_sid`（这里）。
两边互不承认：拿乘客 cookie 的人在后台仍然是未登录，反过来也一样。
这不是多余的隔离——管理员能看到全部乘客、能退款、能改号池，
而乘客 cookie 是在一个对外的注册页上拿到的。

## 用户名 + 密码，没有邮箱验证、没有找回

管理员是内部几个人，不是公开注册的入口。创建走命令行
（`python -m carpool.create_admin`），密码重置也走命令行。
**没有「忘记密码」页面**：那个页面是给外面的人一个猜用户名的接口，
而这里只有几个人、有 SSH 就能重建。

## 7 天滑动，比乘客短

乘客是 30 天（他们只涉及聊天使用权和订单）。后台能改钱、能看所有人，
一个开着的后台标签比一个开着的聊天页值钱得多，所以过期快一档。
有活动就往后推，7 天没动过就要重新登录。

## 审计 actor 是 `admin:<用户名>`

`who.email` 的属性名保留着，因为现有每条管理动作都把 `who.email` 写进审计；
改成 `admin:boss` 让审计里一眼能分清「哪个管理员」和「哪个乘客」，
而调用点一行不用改。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from . import clock, ids, users
from .db import one

COOKIE = "admin_sid"

# 见模块文档：比乘客的 30 天短一档。
SESSION_DAYS = 7

# `last_seen` 的写入节流，和乘客会话同一个理由（每个请求一次写事务会排队）。
TOUCH_SECONDS = 5 * clock.MINUTE

MIN_PASSWORD = 8


@dataclass(frozen=True)
class Admin:
    admin_id: str
    username: str

    @property
    def email(self) -> str:
        """审计里的 actor。见模块文档。"""
        return f"admin:{self.username}"


def create_on(conn: sqlite3.Connection, username: str, password: str,
              at: int | None = None) -> str:
    """建一个管理员。重名或密码太短抛 `ValueError`。

    用户名按原样存、按原样比对（内部账号，大小写是人的习惯，不该被悄悄改）。
    """
    at = clock.now() if at is None else at
    username = username.strip()
    if not username or len(username) > 40:
        raise ValueError("用户名不能为空，也不能超过 40 字")
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"密码至少 {MIN_PASSWORD} 位")
    if one(conn, "SELECT admin_id FROM admins WHERE username=?", username):
        raise ValueError("这个用户名已经有了")
    admin_id = "a_" + ids.token()[:20]
    conn.execute(
        """INSERT INTO admins(admin_id, username, password_hash, status, created_at)
           VALUES (?,?,?, 'active', ?)""",
        (admin_id, username, users.hash_password(password), at),
    )
    return admin_id


def verify_on(conn: sqlite3.Connection, username: str,
              password: str) -> Admin | None:
    """用户名密码对不对。对的返回管理员，错的返回 None。

    调用方要**先跑限流**再调它（一次比对是 10 万轮 pbkdf2）。
    失败不区分「没有这个人」和「密码错」——那是给试探者的两句话。
    """
    row = one(conn, "SELECT * FROM admins WHERE username=?", username.strip())
    stored = row["password_hash"] if row is not None else ""
    # 没有这个人时也跑一次比对，拿一个假哈希当输入：不跑的话「不存在」
    # 会明显更快返回，时间差就是一个枚举用户名的接口。
    if not users.check_password(password, stored or users.DUMMY_HASH):
        return None
    if row is None or row["status"] != "active":
        return None
    return Admin(admin_id=row["admin_id"], username=row["username"])


def session_create_on(conn: sqlite3.Connection, admin_id: str, user_agent: str,
                      ip_digest: str, at: int) -> str:
    sid = ids.session()
    conn.execute(
        """INSERT INTO admin_sessions(sid, admin_id, user_agent, ip_digest,
                                      created_at, last_seen, expires_at)
           VALUES (?,?,?,?,?,?,?)""",
        (sid, admin_id, user_agent[:200], ip_digest, at, at,
         at + SESSION_DAYS * clock.DAY),
    )
    conn.execute("UPDATE admins SET last_login_at=? WHERE admin_id=?",
                 (at, admin_id))
    return sid


def session_resolve_on(conn: sqlite3.Connection, sid: str,
                       at: int) -> Admin | None:
    """这个 cookie 是哪个管理员。失效的一律 None（不区分原因）。"""
    if not sid:
        return None
    row = one(conn, """
        SELECT s.sid, s.admin_id, s.expires_at, s.last_seen, a.username, a.status
        FROM admin_sessions s JOIN admins a ON a.admin_id = s.admin_id
        WHERE s.sid = ? AND s.revoked_at = 0
    """, sid)
    if row is None or row["expires_at"] <= at or row["status"] != "active":
        return None
    if at - row["last_seen"] >= TOUCH_SECONDS:
        conn.execute(
            "UPDATE admin_sessions SET last_seen=?, expires_at=? WHERE sid=?",
            (at, at + SESSION_DAYS * clock.DAY, sid),
        )
    return Admin(admin_id=row["admin_id"], username=row["username"])


def session_revoke_on(conn: sqlite3.Connection, sid: str, admin_id: str,
                      at: int) -> None:
    """退出一个会话。带上 admin_id 做条件：知道别人 sid 的人踢不了别人。"""
    conn.execute(
        """UPDATE admin_sessions SET revoked_at=?
           WHERE sid=? AND admin_id=? AND revoked_at=0""",
        (at, sid, admin_id),
    )


def session_purge_on(conn: sqlite3.Connection, at: int,
                     keep_days: int = 30) -> int:
    cur = conn.execute(
        "DELETE FROM admin_sessions WHERE expires_at < ?",
        (at - keep_days * clock.DAY,),
    )
    return cur.rowcount


def count_on(conn: sqlite3.Connection) -> int:
    return int(one(conn, "SELECT COUNT(*) AS n FROM admins WHERE status='active'")["n"])


def get_on(conn: sqlite3.Connection, username: str) -> Admin | None:
    row = one(conn, "SELECT admin_id, username FROM admins WHERE username=?",
              username.strip())
    return Admin(admin_id=row["admin_id"], username=row["username"]) \
        if row is not None else None


def set_password_on(conn: sqlite3.Connection, admin_id: str, password: str,
                    at: int | None = None) -> None:
    """重置密码。**同时踢掉这个管理员的全部会话**：改密码的意义之一就是
    让可能已经泄漏的那个登录态失效。"""
    at = clock.now() if at is None else at
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"密码至少 {MIN_PASSWORD} 位")
    conn.execute("UPDATE admins SET password_hash=? WHERE admin_id=?",
                 (users.hash_password(password), admin_id))
    conn.execute(
        "UPDATE admin_sessions SET revoked_at=? WHERE admin_id=? AND revoked_at=0",
        (at, admin_id))


def set_status_on(conn: sqlite3.Connection, admin_id: str, status: str,
                  at: int | None = None) -> None:
    at = clock.now() if at is None else at
    if status not in ("active", "disabled"):
        raise ValueError(status)
    conn.execute("UPDATE admins SET status=? WHERE admin_id=?", (status, admin_id))
    if status == "disabled":
        conn.execute(
            "UPDATE admin_sessions SET revoked_at=? WHERE admin_id=? AND revoked_at=0",
            (at, admin_id))
