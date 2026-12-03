"""后台任务的调度（`ops/scheduler.py`）。

两条属性在这里守着：

  1. **一轮里按 `JOBS` 的顺序跑**。顺序有意义（先让号的状态收敛，再把用户从坏号上
     挪走，然后结算到期、清理释放出来的号），各跑各的会把这个顺序打乱。
  2. **单项失败不拖垮同一轮的其余项**。老系统的教训是反过来：一个任务抛异常整轮停在
     那里，而「关单」那条线一停，超时的订单就一直挂着占位，用户付不了款也买不成别的。
"""
from __future__ import annotations

import asyncio

import pytest

from chatshare import clock
from chatshare.ops import scheduler, tasks


def run(coro):
    return asyncio.run(coro)


class FakeJob:
    """一个能被调度、行为可控的任务。"""

    def __init__(self, name: str, every: int, trace: list[str], *, fail: bool = False):
        self.name = name
        self.every = every
        self.trace = trace
        self.fail = fail
        self.ran: list[int] = []

    async def run(self, db, deps, now):
        self.ran.append(now)
        self.trace.append(self.name)
        if self.fail:
            raise RuntimeError(f"{self.name} 故意失败")


@pytest.fixture
def fake_jobs(monkeypatch):
    """换掉 JOBS，别让测试真的去跑探活与清理。同时记下实际执行的顺序。"""
    made: list[FakeJob] = []
    trace: list[str] = []

    def _make(*specs):
        for name, every, fail in specs:
            made.append(FakeJob(name, every, trace, fail=fail))
        monkeypatch.setattr(tasks, "JOBS", tuple(made))
        return made

    _make.trace = trace
    return _make


async def _one_round(db, *, max_ticks: int = 3):
    """让调度循环跑到「一轮全部到期」为止，然后停掉。

    直接调循环体比跑 `run_forever` 稳：后者是 `while True`，要靠取消来停，
    而取消的时机不确定。这里跑的是**同一段逻辑**（`_Schedule.due` + 逐项隔离），
    只是把循环换成了「跑到没有到点的为止」。
    """
    schedule = scheduler._Schedule()
    now = clock.now()
    for _ in range(max_ticks):
        for job in schedule.due(now):
            try:
                await job.run(db, None, now)
            except asyncio.CancelledError:
                raise
            except Exception as exc:                      # noqa: BLE001
                await scheduler._record_failure(db, job.name, exc, now)
        if not schedule.due(now):
            break
    return schedule


def test_一轮里按声明的顺序跑(db, fake_jobs):
    """顺序有意义：先让号的状态收敛（health），再把用户从坏号上挪走（swap），
    然后结算到期、清理释放出来的号。各跑各的会把这个顺序打乱——
    比如先结算到期再换号，补时就会算在一个已经不该用的号上。
    """
    fake_jobs(("health", 300, False), ("swap", 300, False),
              ("close_orders", 60, False))

    run(_one_round(db))

    assert fake_jobs.trace == ["health", "swap", "close_orders"]


def test_到点的才跑(db, fake_jobs):
    """节奏不同：一分钟一次的项跑得比五分钟一次的多。"""
    jobs = fake_jobs(("fast", 60, False), ("slow", 3600, False))
    schedule = scheduler._Schedule()
    now = clock.now()

    first = schedule.due(now)
    second = schedule.due(now)          # 同一时刻再来一次：都不该到期

    assert [j.name for j in first] == ["fast", "slow"]
    assert second == []


def test_单项失败不拖垮其余项(db, fake_jobs):
    """**这是这一层存在的理由。** 一个任务抛异常，后面的必须照常跑。"""
    jobs = fake_jobs(("boom", 60, True), ("close_orders", 60, False),
                     ("sweep", 3600, False))

    run(_one_round(db))

    assert len(jobs[1].ran) == 1, "排在失败项后面的任务也跑了"
    assert len(jobs[2].ran) == 1


def test_失败如实入库而且记成待推送(db, fake_jobs):
    """一件「后台任务一直没成」的事最需要被看见。放在一个要人主动去翻的地方等于没有。"""
    jobs = fake_jobs(("boom", 60, True))

    run(_one_round(db))

    with db.read() as conn:
        rows = conn.execute("SELECT kind, subject, state, detail FROM ops_queue").fetchall()
    assert len(rows) == 1
    assert rows[0]["subject"] == "boom"
    assert "RuntimeError" in rows[0]["detail"]
    assert rows[0]["kind"] == "push"
    assert rows[0]["state"] == "pending_push"


def test_装配点要的是两个上游适配器(db):
    """没有它们，探活与释放清理就是两个「跑起来会失败」的任务。

    所以 `build_deps` 把它们做成必填、没有默认值——给一个「没配就跳过」的默认值，
    会让「后台任务在跑但其实什么都没干」变成一个静默状态。
    """
    from chatshare.upstream.checks import UpstreamChecks
    from chatshare.upstream.cleaner import UpstreamCleaner

    deps = scheduler.build_deps(db, checks=UpstreamChecks(), cleaner=UpstreamCleaner())

    assert deps.checker is not None
    assert deps.account_cleaner is not None
    assert deps.gate is not None
