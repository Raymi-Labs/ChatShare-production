"""容量分配器（Phase 2 · 任务 2.2 + 2.6）。

## 它负责什么

把"有没有位置"（容量）和"能不能用"（资格）分成两次判断，然后把两者都通过的
请求变成一次**可重放的占用**。

```
qualified?  ──否──▶ Refused(reason="not_qualified")
    │是
select()    ──无──▶ NoCapacity(reason="sold_out")
    │有
append(event) ───▶ Lease
```

## 为什么资格在容量之前

反过来的话，一个没有资格的用户会先消耗一次分配尝试——在容量紧张时，这会让
"排队中的合格用户"输给"不合格但先到的人"。而公益不承诺可用性，把拒绝原因
说清楚比抢到位置更重要。

## 为什么 store 是注入的

本模块不直接碰数据库：这样"分配逻辑"和"数据落盘"可以分别测试，也可以在
迁移期把同一个分配器指向新旧两个 store 做影子比对（Phase 3）。

## 与不变量

- I4：占用只由本模块的 `reserve`/`release` 改变，且每次都写事件。
- I5：`capacity.view` 拒绝超卖快照，本模块不吞掉那个错误。
- I7：`request_id` 透传给事件日志去重，重放不会二次扣减。
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from . import capacity as seats
from . import event_log, seat_ids

Site = seat_ids.Site


@dataclass(frozen=True)
class AccountSnapshot:
    """分配器看到的一个账号。只读事实，不带策略。"""

    account_id: str
    capacity: int
    occupied: int
    healthy: bool = True
    # 大类（档位 × 人数）。预留水位按大类扣一次；空字符串归为同一类。
    category: str = ""


class Store(Protocol):
    """分配器需要的全部持久化能力。测试用内存实现，生产用 SQLite 实现。"""

    def accounts(self) -> Sequence[AccountSnapshot]: ...

    def occupy(self, *, account_id: str, site: Site, request_id: str) -> str:
        """占用一个席位，返回它的字符串形式。

        **席位号由 store 分配**，因为它是数据库自增主键，不是分配器能算出来的。
        如果在这里用哈希造号，生产上就会出现一个"看起来像席位、但账本里不存在"
        的字符串——而它会被签名进 pass。
        """
        ...

    def release(self, *, lease_id: str) -> None: ...


@dataclass(frozen=True)
class Lease:
    lease_id: str
    account_id: str
    seat: str
    site: Site


@dataclass(frozen=True)
class Refused:
    """拒绝。`reason` 是给用户看的，`detail` 是给运维看的。"""

    reason: str
    detail: str = ""


class Allocator:
    def __init__(self, store: Store, *, reserve: int = seats.DEFAULT_RESERVE) -> None:
        self._store = store
        self._reserve = reserve

    def _reserve_for(self, site: Site) -> int:
        """预留水位只对**公益借用**生效。

        商业席位就是这辆车本身：5 人车卖 5 个座位，给它留 1 个水位等于少卖
        1 个。R 存在的理由是"商业来了要有位置"，而商业自己不需要为商业预留。
        """
        return self._reserve if site == "public" else 0

    def view(self, site: Site = "public") -> dict[str, seats.CapacityView]:
        """Per-category seat accounting, with the reserve applied per category."""
        return seats.category_view(self._store_for(site).accounts(),
                                   reserve=self._reserve_for(site))

    def _store_for(self, site: Site):
        """按站点取候选集。

        商业视图只该看到能卖的号；公益视图看到全部活号。存储实现了
        `for_site` 就按站点重建，没实现就原样用（内存替身不需要这个区分）。
        """
        factory = getattr(self._store, "for_site", None)
        return factory(site) if factory is not None else self._store

    def reserve(self, site: Site, request_id: str, *, qualified: bool,
                preferred: str | None = None) -> Lease | Refused:
        """为一个合格请求分配席位。

        `qualified` 由站点自己的资格策略给出（2.6）。分配器不认识订单、额度或
        租约——它只知道"有人问位置，够不够"。

        `preferred` 是"我想坐这个号"：公益目录里用户点的是具体账号，而不是
        "随便给我一个"。它仍然要过大类的借出判断——偏好不能突破水位。
        """
        if not request_id:
            raise ValueError("request_id is required")
        if not qualified:
            # 资格失败不消耗容量，也不写事件：它不是一次占用。
            return Refused(reason="not_qualified", detail="site policy denied")

        candidates = [
            seats.Candidate(account_id=account.account_id,
                            capacity=account.capacity,
                            occupied=account.occupied,
                            healthy=account.healthy,
                            category=account.category)
            for account in self._store_for(site).accounts()
        ]
        if preferred:
            allowed = seats.category_view(candidates, reserve=self._reserve_for(site))
            match = next((c for c in candidates if c.account_id == preferred), None)
            if (match is None or not match.healthy
                    or match.capacity - match.occupied <= 0
                    or allowed.get(match.category) is None
                    or allowed[match.category].borrowable <= 0):
                return Refused(reason="sold_out", detail="preferred account is not borrowable")
            chosen = preferred
        else:
            chosen = seats.select(candidates, reserve=self._reserve_for(site))
        if chosen is None:
            return Refused(reason="sold_out", detail="no account has a free seat")

        seat = self._store.occupy(account_id=chosen, site=site, request_id=request_id)
        return Lease(lease_id=f"{site}-{request_id}", account_id=chosen,
                     seat=seat, site=site)

    def release(self, lease_id: str) -> None:
        self._store.release(lease_id=lease_id)


def append_event(conn, *, lease: Lease, request_id: str, at: float, action: str) -> int:
    """把一次占用/释放写进事件日志（I8）。

    单独成一个函数而不是塞进 `Allocator`：分配器要能在没有数据库时被测试，
    而写日志是持久化关注点。
    """
    return event_log.append(conn, request_id=request_id, kind=f"seat.{action}",
                            account_id=lease.account_id, seat=lease.seat,
                            payload={"action": action}, at=at)
