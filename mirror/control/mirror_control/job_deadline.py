"""Wall-clock deadline for the single-threaded POSIX host worker, including I/O."""
import signal
from contextlib import contextmanager

from . import clock


@contextmanager
def deadline(lease_until):
    remaining = lease_until - clock.now()
    if remaining <= 0:
        raise ValueError("job_expired")
    def expired(*args):
        raise ValueError("job_expired")
    previous = signal.signal(signal.SIGALRM, expired)
    timer = signal.setitimer(signal.ITIMER_REAL, remaining)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, *timer)
        signal.signal(signal.SIGALRM, previous)
