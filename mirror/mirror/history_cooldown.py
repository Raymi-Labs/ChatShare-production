"""Account Gate lifetime owns history-only upstream 429 backoff."""
import math
import time
from email.utils import parsedate_to_datetime



def remaining(gate):
    return max(0, math.ceil(getattr(gate, '_history_cooldown_until', 0) - time.monotonic()))


def observe(gate, value):
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        try:
            seconds = math.ceil(parsedate_to_datetime(value).timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            seconds = 60
    gate._history_cooldown_until = max(getattr(gate, '_history_cooldown_until', 0), time.monotonic() + max(0, seconds))
    return remaining(gate)
