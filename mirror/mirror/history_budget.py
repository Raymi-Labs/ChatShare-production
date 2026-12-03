"""One account-wide in-flight history read; foreground precedes recovery.

Cache hits cost nothing. No guessed upstream per-minute quota: existing list
and recovery cadence remain, while Retry-After governs shared cooldown.
"""
import asyncio
from weakref import WeakKeyDictionary

_pools = WeakKeyDictionary()


class Budget:
    def __init__(self):
        self.cooldown_until = 0
        self.lock = asyncio.Lock()
        self.foreground_waiters = 0

    async def acquire(self):
        self.foreground_waiters += 1
        try:
            await self.lock.acquire()
        finally:
            self.foreground_waiters -= 1
        return self.lock.release

    async def try_recovery(self):
        if self.lock.locked() or self.foreground_waiters:
            return None
        # asyncio.Lock.acquire has no suspension when unlocked.
        await self.lock.acquire()
        return self.lock.release


def bind(pool, gate, account):
    budgets = _pools.setdefault(pool, {})
    gate._history_budget = budgets.setdefault(account, Budget())


def get(gate):
    if not hasattr(gate, '_history_budget'):
        gate._history_budget = Budget()
    return gate._history_budget
