"""后台定时任务（方案 07 / 08 里列的那些）。

调度器只做一件事：到点了调 :func:`run_all`。所有任务的实现都在各自的家
（池子、商业、mirror、ops 的其它模块），这里是**唯一的挂载点**——
想知道后台到底在跑什么，看这一个文件就够了。

两条纪律：

* **一个任务失败就让这一轮失败**，不吞异常（errors.py 的说明：让不该发生的
  异常直接暴露，比静默吞掉好）。调度器看到失败就报警，而不是让一轮任务
  半死不活地跑下去。
* **每个任务都要能重入**。任务按当前事实决定做什么，不记「我上次做到哪」：
  号池每轮都在变，一个表示进度的变量只会和事实脱节。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Awaitable, Callable

from chatshare import clock
from chatshare.commerce import entitlements, orders
from chatshare.db import Db
from chatshare.mirror import files
from chatshare.ops import admin, release
from chatshare.pool.release import AccountCleaner
from chatshare.site import session
from chatshare.pool import session_jar, swap
from chatshare.pool.egress_health import EgressHealth, ProbeReport
from chatshare.pool.health import HealthChecker, TickReport
from chatshare.upstream.client import probe_egress
from chatshare.upstream.gate import Gate


@dataclass(frozen=True)
class Deps:
    """一轮任务需要的外部协作者。调度器构造一次，整轮复用。"""

    gate: Gate                          # 出网放行（清理释放出来的号要用）
    checker: HealthChecker              # 主动健康检查
    account_cleaner: AccountCleaner           # 账号级数据的清理口
    egress_health: EgressHealth         # 出口活性的主动探测


async def egress_round(db: Db, deps: Deps, now: int) -> ProbeReport:
    """出口活性一轮：按证据降级 + 主动探测（对齐 v1 的 `proxy_probe`）。

    **为什么要单独一轮**：出口的 `state` 以前没有任何东西在维护——实测 18 个出口
    里 3 个连不上，而 18 个全写着 healthy，新用户被放上去一打开聊天页就是 403。
    探测是唯一能把「出口死了」和「号被限流了」分开的东西，而这两件事的处置
    完全相反（前者迁移，后者退避）。
    """
    return await deps.egress_health.tick(db, probe=probe_egress, at=now)


@dataclass(frozen=True)
class SwapRun:
    swapped: tuple[swap.Swap, ...]
    released: tuple[int, ...]           # 保留期满、正式释放的席位


# ---------------------------------------------------------------- 任务


async def health_round(db: Db, deps: Deps, now: int) -> TickReport:
    """一轮主动检查：完整检查、补探活、故障复查、繁忙超时升级（方案 4.4）。

    冷却中的号由闸口拒绝，池子把拒绝当成「这次不碰」——检查任务不会主动去敲
    正在冷却的号（方案 4.5 点名要改的旧行为）。
    """
    return await deps.checker.tick(now)


async def swap_faults(db: Db, deps: Deps, now: int) -> SwapRun:
    """把故障号上的用户换到健康号上，并处理保留期满的席位（方案 4.6）。

    补时注入的是商业账本那一个家（``admin.commerce_compensate``）：
    池子那边只提供注入点，不复制一份补时逻辑。
    """
    swapped = await swap.handle_faults(db, at=now, compensate=admin.commerce_compensate)
    released = await swap.finalize_retentions(db, at=now)
    return SwapRun(tuple(swapped), tuple(released))


async def settle_expiries(db: Db, deps: Deps, now: int) -> entitlements.ExpiryReport:
    """到期的权益转保留期、保留期满释放席位（方案 5.3）。

    它必须在清理之前跑：先有人释放席位，才有号需要清理，顺序反了会漏号。
    """
    return await entitlements.settle_expiries(db, now=now)


async def release_cleanup(db: Db, deps: Deps, now: int) -> list[release.CleanupReport]:
    """释放出来的独享号：清记忆与个人化，并读回验证（方案 3.3）。

    清不干净的号继续留在待办里，也继续不可分配——这一条比清完更重要。
    """
    return await release.run(db, gate=deps.gate, cleaner=deps.account_cleaner, at=now)


async def snapshot_jars(db: Db, deps: Deps, now: int) -> int:
    """把出网会话里积累的整包 cookie 写回库（对齐 v1 的 `frontend_sync` 缓存）。

    jar 是进程内的，而我们每次部署都会重启。不落库的话，上游刚给的放行票据会
    随重启蒸发，下一个用户撞上的就是挑战页。
    """
    return await session_jar.snapshot(db, at=now)


async def close_orders(db: Db, deps: Deps, now: int) -> list[str]:
    """待付款超过 15 分钟的订单关掉（PRD Q46）。

    规则（时长、状态流转、关单后收款怎么办）只有一个家：``commerce/orders.py``，
    这里不复制一份。
    """
    return await orders.close_expired(db, now=now)


async def prune_audit(db: Db, deps: Deps, now: int) -> int:
    """删掉超过 30 天的管理留痕（方案 8.2）。涉及的只是留痕，业务账本不动。"""
    return await admin.prune_audit(db, at=now)


async def sweep_uploads(db: Db, deps: Deps, now: int) -> int:
    """清掉过期的上传句柄。短期签名地址过期即无用，留着只是风险。"""
    return await files.sweep_expired(db)


async def purge_sessions(db: Db, deps: Deps, now: int) -> int:
    """清掉早就过期的登录会话行。

    **没有这一步的话，登录表只增不减。** 30 天的滑动有效期意味着每个用户每次
    换设备都会留一行，而它们永远不会被删——一个跑了半年的站，这张表会比业务表还大。

    留一段再删（`keep_days`）而不是到期即删：用户回来时「最近登录记录」还要能查到，
    刚过期就删掉会让他看到一片空白，反而像是被清过。
    """
    return await session.purge_expired(db)


@dataclass(frozen=True)
class Job:
    name: str
    every: int                                    # 建议节奏（秒），调度器按它排班
    run: Callable[[Db, Deps, int], Awaitable[object]]


# 顺序有意义：先让号的状态收敛（health），再把用户从坏号上挪走（swap），
# 然后结算到期（expiries）、清理释放出来的号（release_cleanup）。
# 关单那条要跟上 15 分钟这条线，所以每分钟一次；健康检查 5 分钟一轮就够了
# （探活的节奏由池子按 6 小时判，轮询密一点只是让「到点了」不用再多等）。
JOBS: tuple[Job, ...] = (
    # 出口一律排在健康检查前面：一个死出口会让它上面的每个号都「像是坏了」，
    # 先把出口的状态收敛，后面的判断才落在号自己身上。
    Job("egress", clock.MINUTE, egress_round),
    Job("health", 5 * clock.MINUTE, health_round),
    # 快照跟着健康检查一起跑：这一轮本来就刚出过网，jar 里正是最新的那一包。
    Job("session_jar", 5 * clock.MINUTE, snapshot_jars),
    Job("swap", 5 * clock.MINUTE, swap_faults),
    Job("expiries", 10 * clock.MINUTE, settle_expiries),
    Job("release_cleanup", 10 * clock.MINUTE, release_cleanup),
    Job("close_orders", clock.MINUTE, close_orders),
    Job("prune_audit", 6 * clock.HOUR, prune_audit),
    Job("sweep_uploads", clock.HOUR, sweep_uploads),
    Job("purge_sessions", 6 * clock.HOUR, purge_sessions),
)


async def run_all(db: Db, *, deps: Deps, at: int | None = None) -> dict[str, object]:
    """跑一轮。返回每个任务做了什么，调度器把它写成运行记录。"""
    now = clock.now() if at is None else at
    return {job.name: await job.run(db, deps, now) for job in JOBS}
