"""运行态归属：一个账号同一时间只能有一个镜像写它（P0.3）。

## 为什么需要这一层

上游的会话是有状态的。镜像在服务一个号的时候会轮换 session-token、刷新
cookie、写本地 checkpoint。两个镜像同时服务同一个号，就是两个写者各自
把对方刚轮换出来的 token 覆盖掉——`docs/architecture/HEALTH_PROBE_DIAGNOSIS.md`
里那组 split-brain 就是这么来的。

这里把"这个号现在归谁"变成控制面的一条事实，而不是两个进程各自的猜测：

```
claim   ->  空 / 同实例  -> 占用或续期
        ->  他人持有且未过期  -> 拒绝（只给到期时间，不给持有者身份）
release ->  只有持有者能撤销
        过期即空闲：实例崩溃后不需要显式释放，TTL 到期就能被接管
```

## 为什么不直接删过期行

读的时候把 `lease_until <= now` 当成空闲就够了，不必等一个清理任务来删行。
删除会引入一个时间窗口：清理还没跑，claim 就以为有人；或者清理和 claim
并发，两边都以为自己拿到了。**判断只有一个来源**：这一行的到期时间。

## 为什么 409 只回到期时间

调用方需要知道"等多久再来"，不需要知道"现在是谁在服务"。把 instance_id
回给一个非 owner，等于让一个跑错配置的实例看到另一个实例的身份——那是
排查信息，不是鉴权信息，不该从这条拒绝里泄露。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from .db import one

# TTL 的边界。太短会让一次 GC/网络抖动就把号交出去；太长会让崩溃后的
# 接管等太久。生产用一分钟出头（120s），心跳 40s 一次。
MIN_TTL = 1
MAX_TTL = 86400

STATE_OWNED = "owned"


@dataclass(frozen=True)
class Owner:
    """一个账号当前的有效持有者。只在控制面内部流转，不进 HTTP 响应。"""

    instance_id: str
    lease_until: int


def active_owner_on(conn: sqlite3.Connection, account_id: str, at: int) -> Owner | None:
    """这个号现在的有效持有者；空着或已过期都返回 None。

    `<=` 而不是 `<`：到期的那一刻起就视作空闲。租约的语义是"到点失效"，
    不是"到点后还归你一瞬"。
    """
    row = one(conn, "SELECT instance_id, lease_until FROM runtime_owners"
                    " WHERE account_id=?", account_id)
    if row is None:
        return None
    lease_until = int(row["lease_until"])
    if lease_until <= at:
        return None
    return Owner(instance_id=str(row["instance_id"]), lease_until=lease_until)


def owner_instance_on(conn: sqlite3.Connection, account_id: str, at: int) -> str:
    """有效持有者的实例 id；没有人持有返回空串。

    探针路由用它来决定"这次探测结果该记给谁"。
    """
    owner = active_owner_on(conn, account_id, at)
    return owner.instance_id if owner is not None else ""


def conflict_on(conn: sqlite3.Connection, account_id: str, instance_id: str,
                at: int) -> Owner | None:
    """`instance_id` 之外是否还有效持有者；有就返回它（给调用方取到期时间）。"""
    owner = active_owner_on(conn, account_id, at)
    if owner is not None and owner.instance_id != instance_id:
        return owner
    return None


def claim_on(conn: sqlite3.Connection, account_id: str, instance_id: str,
             ttl: int, at: int) -> dict:
    """认领或续期。返回 `{claimed, lease_until}`。

    三种情况：
      * 空 / 已过期  -> 写入新持有者；
      * 同一个实例   -> 续期（这是心跳走的路径）；
      * 他人且未过期 -> 不写，回到期时间。

    全部在调用方的写事务里执行（`Db.write` 的 `BEGIN IMMEDIATE`），所以
    "读一行再决定写不写"不会被另一个 writer 插进来——这正是 SQLite 上
    check-then-act 必须放进 `BEGIN IMMEDIATE` 的原因。
    """
    ttl = int(ttl)
    if not account_id:
        raise ValueError("account_id is required")
    if not instance_id:
        # 空实例 id 会让两个跑错配置的进程互相认成 owner。
        raise ValueError("instance_id is required")
    if ttl < MIN_TTL or ttl > MAX_TTL:
        raise ValueError(f"ttl must be within [{MIN_TTL}, {MAX_TTL}]")

    row = one(conn, "SELECT instance_id, lease_until FROM runtime_owners"
                    " WHERE account_id=?", account_id)
    if row is not None:
        lease_until = int(row["lease_until"])
        holder = str(row["instance_id"])
        if lease_until > at and holder != instance_id:
            return {"claimed": False, "lease_until": lease_until}

    lease_until = at + ttl
    conn.execute(
        """INSERT INTO runtime_owners(account_id, instance_id, lease_until,
                                      heartbeat_at, state)
           VALUES (?,?,?,?,?)
           ON CONFLICT(account_id) DO UPDATE SET
               instance_id=excluded.instance_id,
               lease_until=excluded.lease_until,
               heartbeat_at=excluded.heartbeat_at,
               state=excluded.state""",
        (account_id, instance_id, lease_until, at, STATE_OWNED),
    )
    return {"claimed": True, "lease_until": lease_until}


def release_on(conn: sqlite3.Connection, account_id: str, instance_id: str,
               at: int) -> dict:
    """撤销归属。只有持有者能撤销；已经过期/不存在时是无害的 no-op。"""
    if not account_id or not instance_id:
        raise ValueError("account_id and instance_id are required")
    row = one(conn, "SELECT instance_id, lease_until FROM runtime_owners"
                    " WHERE account_id=?", account_id)
    if row is None:
        return {"released": False}
    holder = str(row["instance_id"])
    lease_until = int(row["lease_until"])
    if holder != instance_id:
        # 未过期的他人持有：409。已过期的旧行不是"持有中"，撤销它是无害的
        # no-op——否则一个晚到的释放请求会让调用方以为自己在跟活人抢号。
        if lease_until > at:
            return {"released": False, "lease_until": lease_until}
        return {"released": False}
    conn.execute("DELETE FROM runtime_owners WHERE account_id=? AND instance_id=?",
                 (account_id, instance_id))
    return {"released": True}


def blocked_accounts_on(conn: sqlite3.Connection, instance_id: str,
                        at: int) -> set[str]:
    """被**其他**未过期实例占着的账号。分配器把它从候选里剔掉。"""
    if not instance_id:
        return set()
    rows = conn.execute(
        "SELECT account_id FROM runtime_owners"
        " WHERE lease_until > ? AND instance_id <> ?", (at, instance_id))
    return {str(row[0]) for row in rows}


class OwnerFilteredStore:
    """分配器 store 的装饰器：隐藏被其他实例持有的账号。

    只在调用方带了 `instance_id` 时使用。没带的调用是兼容期，候选集与
    现在完全一致——这是"护栏不能因为自己而让付费流量中断"那条硬规矩。
    """

    def __init__(self, store, blocked: set[str]) -> None:
        self._store = store
        self._blocked = blocked

    def accounts(self):
        return [a for a in self._store.accounts() if a.account_id not in self._blocked]

    def occupy(self, *, account_id, site, request_id):
        return self._store.occupy(account_id=account_id, site=site,
                                  request_id=request_id)

    def release(self, *, lease_id):
        return self._store.release(lease_id=lease_id)

    def for_site(self, site):
        inner = getattr(self._store, "for_site", None)
        return OwnerFilteredStore(inner(site), self._blocked) if inner else self
