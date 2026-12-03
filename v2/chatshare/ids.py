"""编号生成。

所有对外可见的编号都是随机、不透明、带前缀的。
不要用自增数字：它会泄漏业务量。
"""
import hashlib
import secrets

_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"  # 去掉易混字符


def _rand(n: int) -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(n))


def user_id() -> str:
    return "u_" + _rand(20)


def order_id() -> str:
    return "o_" + _rand(20)


def entitlement_id() -> str:
    return "e_" + _rand(20)


def account_id() -> str:
    return "a_" + _rand(20)


def egress_id() -> str:
    return "g_" + _rand(16)


def session_id() -> str:
    return secrets.token_urlsafe(32)


def token() -> str:
    return secrets.token_urlsafe(32)


def turn_id() -> str:
    return "t_" + _rand(20)


def request_id() -> str:
    return "r_" + _rand(16)


def digest(value: str, *, salt: str = "") -> str:
    """不可逆摘要。所有「要留痕但不想存原文」的地方都走它。

    IP、设备标识、支付账号、回调体——这些我们只需要「是不是同一个」，
    不需要知道是什么。存原文等于给自己攒一份能对上的隐私档案。
    """
    return hashlib.sha256((salt + value).encode()).hexdigest()
