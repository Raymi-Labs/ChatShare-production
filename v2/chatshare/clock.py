"""时间。

全局只在这里取当前时间，测试可以整体冻结或推进。
业务代码一律用 `now()`，不要直接 `time.time()`。
"""
import time
from contextlib import contextmanager

_frozen: list[int | None] = [None]


def now() -> int:
    """当前 UTC 秒。"""
    if _frozen[0] is not None:
        return _frozen[0]
    return int(time.time())


def now_float() -> float:
    if _frozen[0] is not None:
        return float(_frozen[0])
    return time.time()


@contextmanager
def frozen(at: int):
    """测试用：把时间钉在某一刻。"""
    previous = _frozen[0]
    _frozen[0] = int(at)
    try:
        yield
    finally:
        _frozen[0] = previous


def advance(seconds: int) -> None:
    """测试用：推进时间。只在 frozen 状态下有意义。"""
    if _frozen[0] is None:
        raise RuntimeError("advance() 只能在 frozen() 里用")
    _frozen[0] = _frozen[0] + int(seconds)


DAY = 86400
HOUR = 3600
MINUTE = 60
