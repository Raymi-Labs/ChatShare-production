"""标识符与摘要。

**对外可见的 id 一律随机，不用自增。** 自增号会泄漏业务量——订单号从 17 跳到
23，谁都看得出这期间卖了六笔。随机 id 还有一个附带好处：它不可枚举，
试探者没法从自己的订单号推别人的。

字母表去掉了形近字（`0o1lij`），因为这些 id 会被用户念出来、抄到 QQ 群里报障。

`digest` 是另一半：有些东西我们需要知道「是不是同一个」，但不需要知道「是什么」。
登录来源的 IP 就是这样——用来认设备、不用来定位人。存摘要而不存原值，
库被拖走的时候这些东西仍然是不可读的。
"""
from __future__ import annotations

import hashlib
import secrets

# 去掉了 0 o 1 l i j——用户要念它、抄它。
ALPHABET = "23456789abcdefghkmnpqrstuvwxyz"


def _rand(n: int) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(n))


def user() -> str:
    return "u_" + _rand(20)


def order() -> str:
    return "o_" + _rand(20)


def entitlement() -> str:
    return "e_" + _rand(20)


def compensation() -> str:
    """补时的账本号。用户看不到它，但客服报障时会念它——所以还是同一个字母表。"""
    return "c_" + _rand(20)


def announcement() -> str:
    return "a_" + _rand(12)


def request_id() -> str:
    """一次请求的号。**用户会念它、客服会查它**，所以要短、要好念。

    12 个字符（约 57 bit）足够在 7 天的日志里不撞号，而比一行 UUID 好念得多——
    报障时是有人要把它从屏幕上抄到聊天窗口里的。
    """
    return _rand(12)


def session() -> str:
    """会话 id。它就是 cookie 的值，所以要长一点。"""
    return secrets.token_urlsafe(32)


def token() -> str:
    """邮件里的一次性令牌，以及进入聊天的票据。

    和会话 id 一样长：它们都是「拿到就等于是你」的东西。
    """
    return secrets.token_urlsafe(32)


def digest(value: str) -> str:
    """存「是不是同一个」，不存「是什么」。"""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
