"""密码散列。

**格式必须和老项目逐字一致**（`pbkdf2_sha256$<迭代数>$<盐十六进制>$<散列十六进制>`），
否则迁移过来的老用户全部登不上。这不是「选一个安全的算法」，是「认出已有的格式」。

迭代数写在散列串里，所以将来提高迭代数不会让旧密码失效——校验用串里的数，
重新散列用新的数（`needs_rehash`）。
"""
from __future__ import annotations

import hashlib
import hmac
import secrets

ITERATIONS = 100_000
ALGO = "pbkdf2_sha256"

# 密码长度上限。下限一直是 8，上限此前**没有**：一个几 MB 的「密码」会被原样
# 喂进 PBKDF2，是白送出去的 CPU 消耗入口。128 位对任何真实口令都够用。
MAX_PASSWORD_LEN = 128
# SMTP 的路径长度上限（RFC 5321 的 254）。超长邮箱同样只会在投递时失败。
MAX_EMAIL_LEN = 254
MIN_PASSWORD_LEN = 8

SALT_BYTES = 16


def hash_password(password: str, *, iterations: int = ITERATIONS) -> str:
    salt = secrets.token_bytes(SALT_BYTES)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{ALGO}${iterations}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """校验。格式不对一律返回 False——不抛异常，避免把「这行数据坏了」
    变成一条能被探测的差异。"""
    try:
        algo, iters, salt_hex, hash_hex = stored.split("$")
        if algo != ALGO:
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                 bytes.fromhex(salt_hex), int(iters))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk.hex(), hash_hex)


def needs_rehash(stored: str) -> bool:
    """迭代数低于当前标准的，下次登录成功时顺手升级。

    存储的迭代数不是当前值时说明是用旧标准散的——升级的时机只能是
    「用户刚证明他知道密码」的那一刻，因为我们拿不到明文。
    """
    try:
        algo, iters, _, _ = stored.split("$")
    except ValueError:
        return True
    return algo != ALGO or int(iters) < ITERATIONS


def normalize_email(email: str) -> str:
    """归一化后落库。不归一化的话 `A@x.com` 和 `a@x.com` 会是两个账号，
    而它们能收到同一个邮箱的验证信。"""
    return email.strip().lower()


def password_problem(password: str) -> str | None:
    """密码不合规时返回给用户看的一句话，合规返回 None。

    **不设强度要求**（PRD 第 17 题）：只挡「太短」和「太长」这类会坏事的，
    不挡「不够复杂」。
    """
    if len(password) < MIN_PASSWORD_LEN:
        return f"密码至少 {MIN_PASSWORD_LEN} 位。"
    if len(password) > MAX_PASSWORD_LEN:
        return f"密码不能超过 {MAX_PASSWORD_LEN} 位。"
    return None


def email_problem(email: str) -> str | None:
    normalized = normalize_email(email)
    if not normalized:
        return "请填写邮箱。"
    if len(normalized) > MAX_EMAIL_LEN:
        return "邮箱地址过长。"
    if "@" not in normalized or normalized.startswith("@") or normalized.endswith("@"):
        return "邮箱格式不正确。"
    return None
