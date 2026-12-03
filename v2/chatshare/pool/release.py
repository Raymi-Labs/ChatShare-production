"""释放清理：号回池之前，把上一个人的东西清干净（方案 3.3 / 4.6）。

类比：租客退租，保洁不是喊一声「收拾好了」，而是收拾完再回来看一眼。

ChatGPT 的记忆、自定义指令、个性化偏好都是记在**账号**上的，不是记在对话上的。
不清就会这样：用户 A 独享期间教给账号「我是北京的一名医生」，A 到期释放回池，
号分给了用户 B，B 一说话模型就拿 A 的记忆回答。所以这四样必须清，并且要**读回验证**：

| 清什么 | 不清会怎样 |
|---|---|
| 记忆 memories | 上一个用户的个人信息直接进入下一个用户的对话 |
| 自定义指令 instructions | 同上，而且每条对话都会带上 |
| 个性化偏好 personalization | 透出上一个人的习惯 |
| 个人空间内容 workspace | 里面可能有上一个人的材料（Projects、Gists、上传的文件）|

没清干净就不能标记为可再分配。真正的清除与读取动作由 ``upstream/client.py`` 提供，
这里只负责顺序、验证、留痕——以及「宁可不可分配，也不把没清干净的号放出去」这条线。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Protocol, Sequence

from chatshare import clock
from chatshare.db import Db
from chatshare.errors import ChatShareError, Conflict
from chatshare.pool import accounts
from chatshare.upstream.gate import Gate, Lease, Outcome

# 释放时必须清的四样。少一样都算没清干净。
CLEANUP_TARGETS = ("memories", "instructions", "personalization", "workspace")

# 释放清理借用闸口的 credential 通道：它做的都是账号材料与设置的操作。
CLEANUP_KIND = "credential"


class AccountCleaner(Protocol):
    """池子说「清什么」，``upstream/client.py`` 说「怎么清」。

    出网必须用闸口放行时给的 lease（出口与指纹由闸口决定）。读不出内容就抛异常，
    不要返回空列表——「读不到」不等于「已经空了」。
    """

    async def clear(self, lease: Lease, target: str) -> None:
        """清掉一样东西（记忆、自定义指令、个性化偏好、个人空间）。"""

    async def read_back(self, lease: Lease, target: str) -> Sequence[object]:
        """读回来看还剩什么。返回空表示已经干净。"""


@dataclass(frozen=True)
class CleanupResult:
    """一次释放清理的结果。

    `remaining` 带原因，不只是名字——「没清掉」和「为什么没清掉」对管理员是两件事，
    只看名字就得让他自己去翻日志。**原因里不许出现读回来的内容**：
    那正是上一个用户的隐私，抄进队列等于把泄漏换个地方再存一份。
    """

    account_id: str
    ok: bool
    cleaned: tuple[str, ...]
    remaining: tuple[tuple[str, str], ...]


async def release_account(db: Db, account_id: str, *, gate: Gate, cleaner: AccountCleaner,
                          at: int | None = None) -> CleanupResult:
    """把号释放回池：清四样、读回验证、通过了才标记为可再分配。

    只对「已经没人用」的号做。号上还有活跃席位或挂载就直接拒绝——按方案 3.3 的
    那条隐私事故，清理必须发生在换人之前，而不是在换人之后。
    """
    now = clock.now() if at is None else at
    await _require_empty(db, account_id)
    # 先要许可再摘号：被闸口挡下（冷却、故障）就什么都别动，由调用方稍后重试。
    lease = await gate.acquire(account_id, CLEANUP_KIND)
    await _mark_cleaning(db, account_id)

    cleaned: list[str] = []
    remaining: list[tuple[str, str]] = []
    # 默认按「没汇报结果」记账。只有真的跑完才改成别的——
    # 中途抛异常（上游 500、代码 bug）时如果按 ok 结账，
    # 闸口会把这次失败当成成功，顺手把这个号的冷却清掉。
    outcome = Outcome("network_error", detail="释放清理未汇报结果")
    try:
        for target in CLEANUP_TARGETS:
            try:
                await cleaner.clear(lease, target)
                # 清除之后要读回来确认。读不回来才算通过（方案 3.3 的硬要求）。
                left = await cleaner.read_back(lease, target)
            except ChatShareError as exc:
                # 一项失败不放弃其余：多清干净一项是一项。反正这一轮结束之后
                # 号仍然是不可分配的（没清干净就不会被标记可分配）。
                remaining.append((target, str(exc)[:120]))
                continue
            if left:
                # 读回来了就是没清掉。**只记长度，不记内容**——读回来的正是
                # 上一个用户的隐私。
                remaining.append((target, f"读回仍有内容（{_size(left)}）"))
            else:
                cleaned.append(target)
        outcome = (Outcome("upstream_error",
                           detail=f"释放清理 {len(cleaned)}/{len(CLEANUP_TARGETS)} 项")
                   if remaining else Outcome("ok", detail="释放清理"))
    finally:
        await lease.release(outcome)

    ok = not remaining
    if ok:
        # 通过验证才放回池子。这是唯一会把号标成可再分配的地方。
        await accounts.mark_checked(db, account_id, at=now)
    # 没清干净就什么都不做：号停在不可分配。**队列上那一条待办由 ops 关**——
    # 一个「这个号清干净了没有」的问题，只能有一个记录的地方。
    return CleanupResult(account_id, ok, tuple(cleaned), tuple(remaining))


def _size(left: object) -> str:
    """读回来那份东西有多大。只报大小，不报内容。"""
    if isinstance(left, (list, tuple, set)):
        return f"{len(left)} 项"
    return f"{len(str(left))} 字符"


# ---------------------------------------------------------------- 内部


async def _require_empty(db: Db, account_id: str) -> None:
    """释放的前提是没人还在用这个号。"""

    def job(conn: sqlite3.Connection) -> None:
        row = accounts.require(conn, account_id)
        if row["status"] == accounts.LIFECYCLE_DISABLED:
            raise Conflict(f"已下线的号不能释放，先由管理员恢复: {account_id}")
        for table, label in (("seats", "付费席位"), ("trial_mounts", "试用挂载")):
            used = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE account_id=? AND state='active'",
                (account_id,),
            ).fetchone()[0]
            if used:
                raise Conflict(f"号上还有活跃的{label}，不能清理: {account_id}")
        if conn.execute(
            "SELECT COUNT(*) FROM free_mounts WHERE account_id=?", (account_id,)
        ).fetchone()[0]:
            raise Conflict(f"号上还挂着 Free 用户，不能清理: {account_id}")

    await db.run_read(job)


async def _mark_cleaning(db: Db, account_id: str) -> None:
    """先把号从「可分配」上摘下来，再动手清。

    生命周期回到 probing：它的含义是「还没通过检查，不分配」——清理没做完之前
    正是这个状态。健康三态（状态卡）不动：号本身健不健康是另一件事。
    """

    def job(conn: sqlite3.Connection) -> None:
        conn.execute(
            "UPDATE accounts SET status=? WHERE account_id=?",
            (accounts.LIFECYCLE_PROBING, account_id),
        )

    await db.run_write(job)
