"""后台任务的调度。

按 `tasks.JOBS` 里每一项自己写的节奏跑，**在一个轮询里按 JOBS 的顺序执行**：

  * 顺序有意义（先让号的状态收敛，再把用户从坏号上挪走，然后结算到期、
    清理释放出来的号），所以同一轮里必须按声明顺序来，不能各跑各的。
  * 单项失败**不拖垮同一轮的其余项**。老系统的教训是反过来：一个任务抛异常，
    整轮停在那里，而「关单」那条线一停，超时的订单就会一直挂着占位，
    用户付不了款也买不成别的。

轮询间隔比最小的那个节奏小一档就够（最快的一分钟一次，这里 20 秒看一眼）。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from chatshare import clock
from chatshare.db import Db
from chatshare.ops import tasks
from chatshare.pool.egress_health import EgressHealth
from chatshare.pool.health import HealthChecker, UpstreamChecks
from chatshare.pool.release import AccountCleaner
from chatshare.upstream.gate import Gate

# 看一眼「有没有到点」的频率。最快的一项是一分钟一次，20 秒看一眼足够，
# 也不会让「到点」这件事多等太久。
TICK = 20


@dataclass
class _Schedule:
    """每一项下一次该跑的时刻。进程内即可：重启后全部立即跑一遍是对的。"""

    next_at: dict[str, int] = field(default_factory=dict)

    def due(self, now: int) -> list[tasks.Job]:
        """到点的项，按声明顺序。"""
        ready = [job for job in tasks.JOBS
                 if now >= self.next_at.get(job.name, 0)]
        for job in ready:
            self.next_at[job.name] = now + job.every
        return ready


async def _record_failure(db: Db, name: str, error: BaseException, now: int) -> None:
    """失败入库，而且**同时记成待推送**。

    推送本期不做（方案 8.6），但队列先有——一件「后台任务一直没成」的事
    最需要被看见，放在一个要人主动去翻的地方等于没有。
    """
    from chatshare.ops import admin
    await admin.enqueue(db, "push", subject=name,
                        detail=f"后台任务 {name} 失败：{type(error).__name__}: {error}"[:200],
                        push=True, at=now)


async def run_forever(db: Db, *, deps: tasks.Deps, on_tick=None) -> None:
    """调度循环。由应用启动时拉起来，随进程一起结束。

    取消（进程关闭）时**不吞** CancelledError——吞掉会让关闭卡在这里。
    """
    schedule = _Schedule()
    while True:
        now = clock.now()
        for job in schedule.due(now):
            try:
                await job.run(db, deps, now)
            except asyncio.CancelledError:
                raise
            except Exception as exc:                  # noqa: BLE001
                # 单项失败不拖垮其余项。失败如实入库，不静默。
                await _record_failure(db, job.name, exc, now)
            if on_tick is not None:
                on_tick(job.name, now)
        await asyncio.sleep(TICK)


def build_deps(db: Db, *, checks: UpstreamChecks,
               cleaner: AccountCleaner) -> tasks.Deps:
    """把一轮任务需要的东西装配好。

    `checks` 与 `cleaner` 都是必填，**没有默认值**：它们是两个上游协议适配器
    （`chatshare/upstream/checks.py` 与 `cleaner.py`）。给它们一个「没配就跳过」
    的默认值，会让「后台任务在跑但其实什么都没干」变成一个静默状态——
    而这两件事（探活、清理）恰恰是出问题时最需要有人知道的。
    """
    gate = Gate(db)
    return tasks.Deps(
        gate=gate,
        checker=HealthChecker(db, gate, checks),
        account_cleaner=cleaner,
        egress_health=EgressHealth(),
    )


async def start(app) -> asyncio.Task | None:
    """应用启动时拉起调度循环。**没开就返回 None，不报错。**

    为什么要有开关：生产上主站和聊天域是两个进程，**调度器只能跑在一个里**。
    两边都跑会让每一轮任务执行两次——「重复换号」「重复补时」这类问题的来源。
    部署时给主站容器设 `RUN_SCHEDULER=1`。
    """
    from chatshare import config

    # 先看开关再导入：没开的时候连那两个适配器都不该被 import，
    # 否则「没开调度」也会因为一个可选模块缺失而启动失败。
    if not config.settings.run_scheduler:
        return None

    from chatshare.upstream.checks import UpstreamChecks as RealChecks
    from chatshare.upstream.cleaner import UpstreamCleaner

    deps = build_deps(app.state.db, checks=RealChecks(), cleaner=UpstreamCleaner())
    return asyncio.create_task(run_forever(app.state.db, deps=deps))
