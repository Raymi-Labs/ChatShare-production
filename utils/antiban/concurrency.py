"""Non-blocking request accounting, shared by Chat tiers and entry types.

Concurrency admission is disabled. Legacy limit/wait/priority arguments are
accepted but never restrict traffic. Leases retain idempotent lifecycle tracking
for operator visibility and safe proxy maintenance; they are not capacity slots.
"""

import hashlib
from dataclasses import dataclass
from typing import Dict, Optional
from weakref import WeakKeyDictionary

from utils import configs
from utils.antiban import state
from utils.Logger import logger

# Retain the existing registry names for integrations; entries are counters now.
_account_semaphores: Dict[str, "InFlightCounter"] = {}
_account_limits: Dict[str, int] = {}
# Retired semaphores remain visible while an outstanding lease references them.
_semaphore_owners = WeakKeyDictionary()
active_executions = set()



class InFlightCounter:
    """Observe active requests without imposing a concurrency limit or queue."""
    def __init__(self):
        self.count = 0

    async def acquire(self, priority=0):
        self.count += 1
        return True

    def release(self):
        if self.count <= 0:
            raise ValueError('No active request to release')
        self.count -= 1


def in_flight(token: str) -> int:
    """Count live requests across current and retired counter generations."""
    token = state.key(token)
    return sum(
        sem.count
        for sem, (owner, limit) in list(_semaphore_owners.items())
        if owner == token
    )


def anon_id(token: str) -> str:
    """账号的匿名标识。用于日志和指标。

    token 前缀不算脱敏（前缀可直接比对/关联账号），因此这里用不可逆摘要。
    同一 token 稳定，便于按号排查；不同 token 不同；无法反推原值。
    """
    if not token:
        return "anon:none"
    return "anon:" + hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]


@dataclass
class Lease:
    """Own one counter increment; repeated release cannot decrement a peer."""
    token: str
    semaphore: Optional[InFlightCounter] = None
    released: bool = False


def _get_semaphore(token: str, persona: Optional[str] = None) -> InFlightCounter:
    token = state.key(token)
    counter = _account_semaphores.get(token)
    if counter is None:
        counter = InFlightCounter()
        _account_semaphores[token] = counter
        _semaphore_owners[counter] = (token, 0)
    return counter


async def acquire(token: str, persona: Optional[str] = None, max_wait: Optional[float] = None) -> bool:
    """Legacy non-blocking accounting API; prefer per-request leases."""
    return await acquire_lease(token, persona, max_wait) is not None


async def acquire_lease(
    token: str, persona: Optional[str] = None, max_wait: Optional[float] = None, *, priority: int = 0
) -> Optional[Lease]:
    """Always admit immediately. Limits, wait and priority are ignored."""
    if not configs.enable_antiban or not token:
        return Lease(token=token or "", released=True)
    counter = _get_semaphore(token, persona)
    await counter.acquire()
    return Lease(token=token, semaphore=counter)


def release_lease(lease: Optional[Lease]) -> None:
    """按租约释放槽位。重复调用是 no-op，不会放掉别的请求持有的槽位。"""
    if lease is None or lease.released:
        return
    lease.released = True  # 先置位：即便 release 抛错也不会被重复计入
    _release_semaphore(lease.semaphore, lease.token)


def release(token: str) -> None:
    """释放一个并发槽位（旧调用路径，按 token 查表）。

    只适用于「占用与释放之间信号量未被替换」的场景；新代码用 release_lease。
    """
    if not token:
        return
    _release_semaphore(_account_semaphores.get(state.key(token)), token)


def _release_semaphore(sem: Optional[InFlightCounter], token: str) -> None:
    if sem is None:
        return
    try:
        sem.release()
    except ValueError:
        # Legacy over-release must not make the observed request count negative.
        logger.warning(f"[antiban][concurrency] {anon_id(token)} over-release ignored")
