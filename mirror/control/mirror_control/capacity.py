"""Capacity arithmetic and deterministic account selection.

Pure functions only: no database, no IO, no mutable module state. Selection is
deliberately replayable (invariant I8): the same candidate snapshots must
always produce the same account, so ties break on account id instead of dict
or query-row order. A replay that depended on input order would allocate a
different account from the same event log.

The formulas come from docs/architecture/POOL_UNIFICATION_FINAL.md §3; the
allocator semantics come from §4.2.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

# §3.3: keep one seat free for commercial demand. The trough policy may pass 0.
DEFAULT_RESERVE = 1

# 公益席位容量。两个常量语义不同，不能合并为一个值：
# PUBLIC_SEATS_UNASSIGNED: 未激活服役站时，无商业策略的活号按几人车对外展示。
# PUBLIC_SEATS_CAPACITY: 激活服役站后，_validate_public_on 用来拦截超容账号。
# 两者目前值不同（5 vs 6），这是有意为之的产品决策，修改前需要核实两端含义。
PUBLIC_SEATS_UNASSIGNED = 5   # was PUBLIC_SEATS in pool_store.py
PUBLIC_SEATS_CAPACITY = 6     # was PUBLIC_CAPACITY in public_pool_policy.py


@dataclass(frozen=True)
class CapacityView:
    """One account's (or one pool's) seat accounting."""

    capacity: int
    occupied: int
    reserve: int
    borrowable: int


@dataclass(frozen=True)
class Candidate:
    """A snapshot the allocator may choose from.

    ``healthy`` collapses §4.2's health check and breaker state into one flag:
    both mean "do not hand out a new lease on this account". Keeping them as
    one bool here avoids inventing a second health vocabulary in the pure
    layer; the control plane owns the real liveness signals.
    """

    account_id: str
    capacity: int
    occupied: int
    healthy: bool = True
    # 大类 = 档位 × 人数（`plus:5`）。预留水位按**大类**留一个，
    # 不是每个账号留一个：5 个号各空 1 席时，每号留 1 会让公益一个也借不到，
    # 每类留 1 则能借 4 个。空字符串表示调用方没有分类信息，归为同一类。
    category: str = ""


def _require_non_negative(name: str, value: int) -> None:
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value}")


def capacity_of(pool_policy: str) -> int:
    """Return the seat count a commercial pool policy allows.

    Unknown policies are rejected instead of defaulting to a number. A silent
    default would turn a typo or a retired product into a real allocation of
    seats that were never sold.
    """
    # Local import: commerce will eventually import this module for the
    # allocator, and a top-level import here would then be a cycle. The other
    # direction is safe because commerce defines LIMITS before any call runs.
    from .commerce import LIMITS

    if not isinstance(pool_policy, str) or pool_policy not in LIMITS:
        known = ", ".join(sorted(LIMITS))
        raise ValueError(f"unknown pool_policy {pool_policy!r}; expected one of {known}")
    return LIMITS[pool_policy]


def view(capacity: int, occupied: int, reserve: int) -> CapacityView:
    """Return the seat accounting for one account or an aggregate pool.

    Negative values and ``occupied > capacity`` are refused rather than
    clamped. That snapshot means the ledger already oversold (invariant I5);
    reporting ``borrowable == 0`` would hide the violation and let allocation
    continue on top of it. The only clamp is ``max(0, ...)``, which is the
    specified formula for the reserve waterline.
    """
    _require_non_negative("capacity", capacity)
    _require_non_negative("occupied", occupied)
    _require_non_negative("reserve", reserve)
    if occupied > capacity:
        raise ValueError(f"occupied ({occupied}) exceeds capacity ({capacity})")
    return CapacityView(capacity, occupied, reserve,
                        max(0, capacity - occupied - reserve))


def category_view(candidates: Iterable[Candidate], *,
                  reserve: int = DEFAULT_RESERVE) -> dict[str, CapacityView]:
    """One seat accounting per category (tier × seat count).

    This is the number the reserve acts on. Summing first and subtracting the
    reserve **once per category** is the whole point: free seats scattered
    across many accounts still add up to a borrowable pool, while "one seat
    reserved per account" consumes them one account at a time and can leave a
    category with nothing to lend despite having free seats.

    Unhealthy candidates are excluded from **both** capacity and occupied.
    They cannot receive a new lease, so letting their free seats inflate the
    category sum reports phantom borrowable seats. ``select()`` checks health
    per candidate as well; excluding them here keeps every view of the same
    snapshot consistent with what may actually be handed out.
    """
    _require_non_negative("reserve", reserve)
    groups: dict[str, list[int]] = {}
    for candidate in candidates:
        if not candidate.healthy:
            continue
        group = groups.setdefault(candidate.category, [0, 0])
        group[0] += candidate.capacity
        group[1] += candidate.occupied
    return {name: view(capacity, occupied, reserve)
            for name, (capacity, occupied) in groups.items()}


def select(candidates: Iterable[Candidate], *,
           reserve: int = DEFAULT_RESERVE) -> str | None:
    """Pick the account with the most free seats, or ``None``.

    §4.2 with the reserve applied **per category** (§0 of the merge plan):

    * a category may lend only while ``Σ(capacity − occupied) > reserve``;
    * within a lending category, an account needs a free seat of its own;
    * the winner is ``argmax (capacity − occupied)``, ties by account id, so a
      replay over the same snapshots picks the same account (I8).

    An account's own free seats are not reduced by the reserve: reserving one
    seat in the category does not make each account one seat smaller.
    """
    _require_non_negative("reserve", reserve)
    rows = list(candidates)
    borrowable = {name: item.borrowable
                  for name, item in category_view(rows, reserve=reserve).items()}
    best_key: tuple[int, str] | None = None
    best_id: str | None = None
    for candidate in rows:
        free = candidate.capacity - candidate.occupied
        # An unhealthy or exhausted account is never a candidate (§4.2), even
        # when it happens to have the most free seats. A category with nothing
        # borrowable lends nothing, however empty one account in it looks.
        if not candidate.healthy or free <= 0 or borrowable.get(candidate.category, 0) <= 0:
            continue
        key = (-free, candidate.account_id)
        if best_key is None or key < best_key:
            best_key, best_id = key, candidate.account_id
    return best_id
