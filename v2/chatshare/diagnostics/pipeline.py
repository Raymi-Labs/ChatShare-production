"""诊断日志的写入口（方案 6.5、7.6）。

**写日志不许占请求流水线。** 所以 :meth:`Pipeline.emit` 是同步的、只碰内存：
它做一次预算判断、一次编码，把行推进队列就返回，全程微秒级（方案 6.5 要求忙时排队
≤ 50ms）。真正落盘由后台任务批量做——一次 ``open/write``，不是一条一次。

队列满了也不阻塞：丢**最不重要的**那一条（正常请求的摘要先丢，失败记录留到最后），
并且计数。方案 7.6 约束三点名的就是这个：「队列满了会丢事件，丢了多少没有记录」
是旧系统的问题，新系统入队、丢弃、落盘失败都要计数。

进程级实例由 :func:`current` 按 ``config`` 建好，生产路径上只有
:mod:`chatshare.mirror.chat` 调 :func:`emit`。
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, replace

from chatshare import clock, config
from chatshare.diagnostics.budget import MB, Budget
from chatshare.diagnostics.store import Event, Store, day, dropped_line, encode
from chatshare.errors import Denied

# 攒批的节奏与一次写多少。
DRAIN_INTERVAL = 0.2
BATCH = 500
# 队列上限：按上面的节奏，正常量下永远到不了；到了就说明积压，丢最不重要的并计数。
QUEUE_MAX = 4096

# 「没进日志」的几种原因。``dropped`` 是这几个的和，读日志的人先看总数再看拆分。
DROP_REASONS = ("budget", "queue", "credential", "sampling")


@dataclass(frozen=True)
class Stats:
    """日志自己的账（方案 7.6 约束三）。"""

    emitted: int      # 交进来的
    written: int      # 落盘的
    dropped: int      # 没进日志的（超预算、队列满、采样跳过、凭据拦截）
    sampled: int      # 落了盘但标着「这是采样数据」
    trimmed: int      # 超预算时降级成摘要（只留事实）
    rejected: int     # 因为有凭据被拦下的
    write_failures: int


class Pipeline:
    """入队 → 批量落盘。"""

    def __init__(self, store: Store, budget: Budget, *, queue_max: int = QUEUE_MAX,
                 batch: int = BATCH, interval: float = DRAIN_INTERVAL) -> None:
        self._store = store
        self._budget = budget
        self._queue_max = queue_max
        self._batch = batch
        self._interval = interval
        self._queue: deque[tuple[int, str, bool]] = deque()
        self._driver: asyncio.Task[None] | None = None
        self._emitted = 0
        self._written = 0
        self._sampled = 0
        self._trimmed = 0
        self._rejected = 0
        self._write_failures = 0
        self._missing = 0
        self._extra: dict[str, int] = {}
        # 预算从「今天这个文件已经有多大」接着算：每日额度是硬预算，
        # 进程中途重启一次就重新发一遍额度，等于没有预算。
        self._budget.charge(store.day_size(clock.now()), at=clock.now())

    @property
    def store(self) -> Store:
        return self._store

    def stats(self) -> Stats:
        return Stats(emitted=self._emitted, written=self._written, dropped=self._missing,
                     sampled=self._sampled, trimmed=self._trimmed, rejected=self._rejected,
                     write_failures=self._write_failures)

    def pending(self) -> int:
        """还在队列里、没落盘的条数。"""
        return len(self._queue)

    # ---------- 写入口 ----------

    def emit(self, event: Event) -> None:
        """交一条事件。**同步、只碰内存**，请求路径不等它。

        必须在事件循环里调用（生产路径都是从 async 代码进来的）：后台落盘任务要挂到
        当前循环上。
        """
        self._emitted += 1
        decision = self._budget.decide(event, at=event.at)
        if not decision.keep:
            self._miss("budget" if decision.why == "over_budget" else "sampling")
            return
        if decision.sampled:
            self._sampled += 1
        if decision.why == "trimmed":
            self._trimmed += 1

        trimmed = replace(event, level=decision.level, sampled=decision.sampled)
        try:
            line = encode(trimmed)
        except Denied:
            # 凭据检查是硬闸门：宁可丢这一条并计数，也不让它落盘。
            self._rejected += 1
            self._miss("credential")
            return
        self._admit(event.at, line, decision.level)
        self._wake()

    # ---------- 队列 ----------

    def _admit(self, at: int, line: str, level: str) -> None:
        if len(self._queue) >= self._queue_max:
            self._evict()
        self._queue.append((at, line, level == "full"))

    def _evict(self) -> None:
        """丢最不重要的那一条：先丢正常请求的摘要，全是要紧的才丢最旧的。"""
        for index, entry in enumerate(self._queue):
            if not entry[2]:
                del self._queue[index]
                self._miss("queue")
                return
        self._queue.popleft()
        self._miss("queue")

    def _miss(self, why: str) -> None:
        self._missing += 1
        self._extra[why] = self._extra.get(why, 0) + 1

    def _wake(self) -> None:
        if self._driver is None or self._driver.done():
            self._driver = asyncio.get_running_loop().create_task(self._drive())

    # ---------- 落盘 ----------

    async def _drive(self) -> None:
        """后台任务：攒够一批或等够一个间隔就写一次，写完再等。"""
        try:
            while self._queue:
                await asyncio.sleep(self._interval)
                await self.flush()
        finally:
            self._driver = None

    async def flush(self) -> int:
        """把队列里的事件立刻落盘（最多 ``batch`` 条），返回写了几条。

        攒批的另一半在这里：一次 flush 只做一次（每天文件的）写入，不是一条一次。
        """
        taken: list[tuple[int, str]] = []
        while self._queue and len(taken) < self._batch:
            at, line, _ = self._queue.popleft()
            taken.append((at, line))
        moment = max((at for at, _ in taken), default=clock.now())
        if taken:
            by_day: dict[str, list[str]] = {}
            for at, line in taken:
                by_day.setdefault(day(at), []).append(line)
            for stamp, lines in by_day.items():
                first = min(at for at, _ in taken if day(at) == stamp)
                self._written += self._append(lines, at=first)

        # 丢了多少也要进日志（方案 7.6 约束二、三）。预算那边记的是「写下去的
        # 长什么样」（采样、降级），这边记的是「丢了什么、为什么丢」——
        # 一件事实只有一个记账的地方，两边都记会互相翻倍。
        counts = self._budget.take_counts()
        for name, value in self._extra.items():
            counts[name] = counts.get(name, 0) + value
        self._extra = {}
        if counts:
            counts["dropped"] = sum(counts.get(name, 0) for name in DROP_REASONS)
            self._append([dropped_line(at=moment, counts=counts)], at=moment)
        return len(taken)

    def _append(self, lines: list[str], *, at: int) -> int:
        """一次落盘。失败要计数——日志坏了本身也是一件要知道的事。"""
        try:
            size = self._store.append_many(lines, at=at)
        except OSError:
            self._write_failures += 1
            self._extra["write_failure"] = self._extra.get("write_failure", 0) + len(lines)
            return 0
        self._budget.charge(size, at=at)
        return len(lines)


# ---------------------------------------------------------------- 进程级实例

_current: Pipeline | None = None


def build(*, store: Store | None = None, budget: Budget | None = None,
          queue_max: int = QUEUE_MAX) -> Pipeline:
    """按 ``config`` 建一个管道。测试传自己的 ``store`` 隔离目录。"""
    return Pipeline(
        store or Store(config.settings.log_dir, retain_days=config.settings.log_retain_days),
        budget or Budget(daily_bytes=config.settings.log_daily_budget_mb * MB),
        queue_max=queue_max)


def current() -> Pipeline:
    """进程级的管道。第一次用到时建好（和 ``config.settings`` 一样是全局单例）。"""
    global _current
    if _current is None:
        _current = build()
    return _current


def use(pipe: Pipeline | None) -> None:
    """换掉进程级的管道。测试用隔离目录，避免写进生产日志目录。"""
    global _current
    _current = pipe


def emit(event: Event) -> None:
    """把一条事件交给进程级的管道。生产路径上唯一要调的就是它。"""
    current().emit(event)
