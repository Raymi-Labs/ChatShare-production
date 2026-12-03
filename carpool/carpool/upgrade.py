"""拼车升独享：什么时候能原地升，要补多少钱。

规则来自 PRD 04「R2 拼车升级独享」，两种情况：

**车上只有他一个人 → 原地升级。** 那个上游号直接改成独享，历史不动，
到期时间不变，只补差价。判断条件是「车上没有别人」，**包括处在保留期的人**
——保留期的那位还能续费回来，他回来时车已经是别人的独享了。

**车上还有别人 → 另买一个独享。** 不能拒绝，也不能把别人的车改成独享
（那等于改掉同车几个人买到的东西）。所以那条路是「分配另一个号」，
由分座那一侧负责，这里只回答「能不能原地升」。

差价按腾讯云包年包月升配的算法，统一按 30 天目录价折算：

    升级费用 = (独享 30 天价 − 原车型 30 天价) ÷ 30 × 剩余天数，向上取整到元

剩余天数**按小时精确算**（design-v2 05），最后一步向上取整到元。
PRD 那张对照表就是这份算法的验收数据，测试里逐格核过。
"""
from __future__ import annotations

import math
import sqlite3

from . import allocate, offers

# 折算差价用的标称月长。PRD 原文就是「÷ 30」，不是按自然月算的。
NOMINAL_DAYS = 30

SECONDS_PER_DAY = 24 * 3600

# 最后一步的取整单位：元。
YUAN = 100


def daily_difference_minor(conn: sqlite3.Connection, tier: str,
                           from_seats: int) -> float:
    """每天差多少分。可以不是整数——PRD 的对照表里 Plus 3 人车是 ¥3.43，
    那是显示值，算的时候用的是 10300 ÷ 30。"""
    month = offers.DEFAULT_DAYS
    exclusive = _month_price(conn, tier, offers.EXCLUSIVE_SEATS, month)
    current = _month_price(conn, tier, from_seats, month)
    return (exclusive - current) / NOMINAL_DAYS


def upgrade_fee_minor(conn: sqlite3.Connection, tier: str, from_seats: int,
                      remaining_seconds: int) -> int:
    """原地升级要补的钱（分）。已经到期或算出来是负数时返回 0。

    负数出现在「原车型比独享还贵」时（价格表被人改乱了）。返回 0 而不是
    负数的意思是「不用补」，而不是「退钱给你」——退款是另一条流程，
    不能让它从一条按天数折算的公式里漏出来。
    """
    if remaining_seconds <= 0:
        return 0
    days = remaining_seconds / SECONDS_PER_DAY
    raw = daily_difference_minor(conn, tier, from_seats) * days
    if raw <= 0:
        return 0
    return int(math.ceil(raw / YUAN)) * YUAN


def _month_price(conn: sqlite3.Connection, tier: str, seats: int, days: int) -> int:
    offer = offers.get_on(conn, offers.offer_id_of(tier, seats, days))
    if offer is None:
        raise KeyError(f"价表里没有 {tier}-{seats}-{days}d")
    return offer.price_minor


def can_upgrade_in_place(conn: sqlite3.Connection, account_id: str) -> bool:
    """这个号上现在只有他一个人吗（含保留期的人）。"""
    return allocate.occupants_on(conn, account_id) == 1
