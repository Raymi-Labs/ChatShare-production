"""时间。

全站只有一个时钟入口，而且只有一种时间表示：**UTC 整数秒**。

两件事因此变得简单。一是所有时间算术都是整数算术——没有时区、没有夏令时、
没有浮点误差，`ends_at > now()` 就是它看起来的意思。二是测试可以把时间钉住：
到期、保留期、票据过期这些规则全都只依赖 `now()`，钉住它就能在一个测试里
走完三十天。

**日期只在渲染时出现。** 用户看到的「10 月 29 日到期」是北京时间，但那是
模板的事，库里存的永远是秒。两者混在一起会出一类很难查的错：同一个时刻在
两处算出不同的日子。
"""
from __future__ import annotations

import time as _time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

MINUTE = 60
HOUR = 3600
DAY = 86400

# 用户看到的日期按北京时间渲染——他手机上的日期就是这个。
BEIJING = timezone(timedelta(hours=8))

_frozen: int | None = None


def now() -> int:
    """现在，UTC 整数秒。"""
    return _frozen if _frozen is not None else int(_time.time())


@contextmanager
def frozen(at: int) -> Iterator[None]:
    """把时钟钉在某一刻。只给测试用。"""
    global _frozen
    before = _frozen
    _frozen = int(at)
    try:
        yield
    finally:
        _frozen = before


def advance(seconds: int) -> None:
    """让钉住的时钟往前走。只给测试用，没钉住时是错用。"""
    global _frozen
    if _frozen is None:
        raise RuntimeError("时钟没有被钉住，advance 无从下手")
    _frozen += int(seconds)


def day_of(at: int) -> str:
    """那一刻在北京是哪一天，`YYYY-MM-DD`。"""
    return datetime.fromtimestamp(at, BEIJING).strftime("%Y-%m-%d")


def ceil_hours(seconds: int) -> int:
    """向上取整到小时。补时按小时算，不足一小时也算一小时。"""
    if seconds <= 0:
        return 0
    return -(-int(seconds) // HOUR)
