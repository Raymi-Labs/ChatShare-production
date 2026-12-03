"""用户与密码。

## 密码哈希的格式是抄来的，这是故意的

`pbkdf2_sha256$<迭代数>$<盐>$<哈希>`，10 万次迭代——和 V1/V2 逐字节相同。
理由不是省事：格式一样，**以后把老用户迁过来时他们的密码直接能用**，
不需要让所有人重置一次密码。

用 `hmac.compare_digest` 比较，不用 `==`。两个字符串用 `==` 比较时，
越早出现的差异返回越快，这个时间差能被用来逐字节猜出哈希值。

## 未验证的用户也能登录

`status` 里没有 `unverified`。验证邮箱和能不能进门是两件事：
用户注册完回来就被挡在门外，而他要的那封邮件可能还在路上——这是最糟的首次体验。
所以未验证的用户能登录、能看 Dashboard，只是拿不到权益（买不了东西）。
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
from dataclasses import dataclass

from . import ids
from .db import one
from .errors import Conflict, NotFound

ITERATIONS = 100_000
ACTIVE = "active"
BANNED = "banned"

# 一个真实格式的 pbkdf2 哈希，用来在「这个人不存在」时也走完一次比较。
# 它对应的密码无人知晓（随机生成过一次，没有记下来），所以它永远不会匹配。
# 放在这里而不是某个路由文件里：乘客登录和管理员登录用的是同一条时间侧信道。
DUMMY_HASH = ("pbkdf2_sha256$100000$"
              "00000000000000000000000000000000$"
              "0000000000000000000000000000000000000000000000000000000000000000")


@dataclass(frozen=True)
class User:
    user_id: str
    email: str
    status: str
    verified_at: int
    created_at: int
    # **存量字段，不再是通行证。** 2026-10-17 后台改成独立的管理员账号
    # （`admins` 表 + `admin_sid`），这一列留在库里只是为了让备份格式和迁移
    # 不用动；它不参与任何一条判断。别在这里加新逻辑。
    is_admin: bool = False
    # 注销生效的时刻。0 = 没注销。
    #
    # 它和 `status` 分开：**「被封」和「自己注销了」是两件事**，
    # 后台要分得开（一个是要处置的人，一个是不该再打扰的人）。
    deleted_at: int = 0

    @property
    def verified(self) -> bool:
        return self.verified_at > 0

    @property
    def deleted(self) -> bool:
        return self.deleted_at > 0


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${salt.hex()}${digest.hex()}"


def _check_werkzeug_scrypt(password: str, stored: str) -> bool:
    """验证 werkzeug scrypt 格式：scrypt$<salt_hex>$<hash_hex>

    werkzeug 默认参数：n=2**15, r=8, p=1, dklen=64。
    Python 3.6+ 内置 hashlib.scrypt，无需额外依赖。
    """
    try:
        _, salt_hex, want_hex = stored.split("$")
        salt = bytes.fromhex(salt_hex)
        got = hashlib.scrypt(password.encode("utf-8"), salt=salt,
                             n=2**15, r=8, p=1, dklen=64)
        return hmac.compare_digest(got.hex(), want_hex)
    except (ValueError, AttributeError, OSError):
        return False


def check_password(password: str, stored: str) -> bool:
    """密码对不对。格式不认识时返回 False 而不是抛错。

    支持两种格式：
    1. 本系统原生格式：pbkdf2_sha256$iterations$salt_hex$digest_hex
    2. werkzeug scrypt 旧格式（从 chatshare-site 迁移的账号）：scrypt$salt$hash
       成功后由调用方重新用原生格式保存（透明迁移）。
    """
    try:
        if stored.startswith("scrypt$"):
            return _check_werkzeug_scrypt(password, stored)
        algorithm, iterations, salt_hex, want = stored.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        got = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                  bytes.fromhex(salt_hex), int(iterations))
        return hmac.compare_digest(got.hex(), want)
    except (ValueError, AttributeError):
        return False


def normalize(email: str) -> str:
    """邮箱统一成小写去空格。

    大小写不敏感是用户的预期（他不记得注册时有没有大写），
    而且 `email` 上有唯一索引——不统一的话 `A@x.com` 和 `a@x.com`
    会变成两个账号，而订单归属认的是邮箱。
    """
    return email.strip().lower()


def _row_to(row: sqlite3.Row) -> User:
    return User(user_id=row["user_id"], email=row["email"], status=row["status"],
                verified_at=row["verified_at"], created_at=row["created_at"],
                deleted_at=row["deleted_at"], is_admin=bool(row["is_admin"]))


def create_on(conn: sqlite3.Connection, email: str, password: str, at: int) -> str:
    """建一个用户，返回 `user_id`。邮箱重复时 `Conflict`。"""
    email = normalize(email)
    user_id = ids.user()
    try:
        conn.execute(
            """INSERT INTO users(user_id, email, password_hash, status, verified_at, created_at)
               VALUES (?,?,?,?,0,?)""",
            (user_id, email, hash_password(password), ACTIVE, at),
        )
    except sqlite3.IntegrityError as exc:
        raise Conflict("这个邮箱已经注册过了") from exc
    return user_id


def get_on(conn: sqlite3.Connection, user_id: str) -> User:
    row = one(conn, "SELECT * FROM users WHERE user_id=?", user_id)
    if row is None:
        raise NotFound("用户不存在")
    return _row_to(row)


def by_email_on(conn: sqlite3.Connection, email: str) -> User | None:
    row = one(conn, "SELECT * FROM users WHERE email=?", normalize(email))
    return _row_to(row) if row else None


def password_of_on(conn: sqlite3.Connection, user_id: str) -> str:
    row = one(conn, "SELECT password_hash FROM users WHERE user_id=?", user_id)
    if row is None:
        raise NotFound("用户不存在")
    return row["password_hash"]


def set_password_on(conn: sqlite3.Connection, user_id: str, password: str) -> None:
    """改密码。**调用方必须紧接着吊销全部会话**——见 `sessions.revoke_all_on`。

    这里不顺手吊销，因为「改密码」和「吊销会话」在不同的表上，
    而把它们绑在一个函数里会让「只改密码不吊销」这种需求（如果以后有）
    需要绕过这个函数。调用点只有两个（改密、重置），两边都有测试钉着。
    """
    conn.execute("UPDATE users SET password_hash=? WHERE user_id=?",
                 (hash_password(password), user_id))


def mark_verified_on(conn: sqlite3.Connection, user_id: str, at: int) -> None:
    """标成已验证。已经验证过的不覆盖时间——第一次才算。"""
    conn.execute("UPDATE users SET verified_at=? WHERE user_id=? AND verified_at=0",
                 (at, user_id))


def log_login_on(conn: sqlite3.Connection, email: str, ok: bool, reason: str,
                 user_agent: str, ip_digest: str, at: int) -> None:
    """记一次登录尝试，**成功和失败都记**。

    只记成功的话，用户问「是不是有人在登我的号」时答不出来。
    """
    conn.execute(
        """INSERT INTO login_events(email, ok, reason, user_agent, ip_digest, at)
           VALUES (?,?,?,?,?,?)""",
        (normalize(email), 1 if ok else 0, reason, user_agent, ip_digest, at),
    )


def recent_logins_on(conn: sqlite3.Connection, email: str,
                     limit: int = 10) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM login_events WHERE email=? ORDER BY at DESC LIMIT ?",
        (normalize(email), limit),
    ).fetchall()
