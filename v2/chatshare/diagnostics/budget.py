"""日志预算（方案 7.6 约束二）。

**为什么有这个东西**：验收日 11.5 小时写了 330MB 诊断日志。照这个速度 7 天就是 4.7GB，
而这台机器只剩 9.4GB，还要放数据库、备份和发布包。给日志的硬预算是 7 天 1.5GB，
每天约 200MB（``LOG_DAILY_BUDGET_MB``）。

靠三件事做到，顺序就是它们的重要性：

1. **正常请求只记摘要，失败和关键事件记完整**。这是最有效的一条，所以它在预算之前
   先起作用——绝大多数事件是正常请求，它们本来就不该带 detail。
2. **高频重复事件采样**，并在日志里标明这是采样数据（``sampled: true``）。
3. **超预算时丢弃最不重要的**。丢的是正常请求；失败记录**不丢**，只降级成摘要——
   把「这次失败了」这个事实留下，把 detail 舍掉。一条失败都不记的日志是没用的。

**「看不到日志」和「没有故障」是两件事**，所以每一次丢弃都计数，并写进日志本身
（管道落盘时附一行 ``store.dropped_line`` 的计数）：读日志的人要能看出这一段是空白
还是被丢了。
"""
from __future__ import annotations

from dataclasses import dataclass

from chatshare import clock
from chatshare.diagnostics.store import FULL, PROBLEM_OUTCOMES, SUMMARY, Event, Level

MB = 1024 * 1024

# 采样的门槛：同一类事件（同 kind / feature / outcome / reason）一天里第 20 条之后
# 每 10 条留 1 条。和方案 7.4 的阈值一样是**初始值**，上线后按实际量调整。
SAMPLE_AFTER = 20
SAMPLE_EVERY = 10

# 关键事件：不看 outcome 也要完整记下来的一类（后台任务、进入聊天这类结构性事件）。
CRITICAL_KINDS: frozenset[str] = frozenset({"job", "incident"})


@dataclass(frozen=True)
class Decision:
    """一条事件该怎么记。``keep=False`` 的每一条都会被计数，不会静默消失。"""

    keep: bool
    level: Level
    sampled: bool
    why: str  # ok / fail / sampled / over_budget / trimmed


def wants_full(event: Event) -> bool:
    """这条要不要记完整：知道原因的失败（含空回复）、未知，以及关键事件。

    「已离开」不在此列——它不计入故障（设计 7.4），也不需要完整细节。
    """
    return event.outcome in PROBLEM_OUTCOMES or event.kind in CRITICAL_KINDS


class Budget:
    """一天一块的字节额度。跨天自动清零（按 ``clock`` 的 UTC 日）。"""

    def __init__(self, *, daily_bytes: int, sample_after: int = SAMPLE_AFTER,
                 sample_every: int = SAMPLE_EVERY) -> None:
        self.daily_bytes = daily_bytes
        self.sample_after = sample_after
        self.sample_every = sample_every
        self._day = ""
        self._spent = 0
        self._seen: dict[tuple[str, str, str, str], int] = {}
        self._counts: dict[str, int] = {}

    # ---------- 记账 ----------

    def _roll(self, at: int) -> None:
        stamp = _stamp(at)
        if stamp != self._day:
            self._day = stamp
            self._spent = 0
            self._seen.clear()

    def spent(self) -> int:
        return self._spent

    def remaining(self) -> int:
        return max(0, self.daily_bytes - self._spent)

    def over(self) -> bool:
        return self._spent >= self.daily_bytes

    def charge(self, size: int, *, at: int) -> None:
        """落盘之后按实际字节数记账。"""
        self._roll(at)
        self._spent += size

    def take_counts(self) -> dict[str, int]:
        """取出并清空「自从上次落盘以来丢了什么」。写进日志之后就清零。"""
        counts, self._counts = self._counts, {}
        return counts

    def counts(self) -> dict[str, int]:
        return dict(self._counts)

    def _count(self, name: str, amount: int = 1) -> None:
        self._counts[name] = self._counts.get(name, 0) + amount

    # ---------- 判断 ----------

    def decide(self, event: Event, *, at: int) -> Decision:
        """这条事件怎么记。**每一条都有明确去处**，没有「静默丢弃」这一档。

        这里只记**写下去的东西长什么样**（sampled / trimmed）。「丢了什么、为什么丢」
        由管道统计（``Pipeline``）——它经手全部去处（超预算、队列满、凭据、采样），
        一件事实只能有一个记账的地方，两边都记会互相翻倍。
        """
        self._roll(at)
        if wants_full(event):
            if self.over():
                # 失败记录不丢：detail 舍掉，事实留下。日志里的失败次数仍然是真的。
                self._count("trimmed")
                return Decision(keep=True, level=SUMMARY, sampled=False, why="trimmed")
            return Decision(keep=True, level=FULL, sampled=False, why="fail")

        # 正常请求只记摘要，而且高频重复的那些只留样。
        key = (event.kind, event.feature, event.outcome, event.reason)
        seen = self._seen.get(key, 0) + 1
        self._seen[key] = seen
        if seen > self.sample_after:
            if (seen - self.sample_after) % self.sample_every == 1:
                # 留下来的是采样数据，日志里要标明（``sampled: true``），
                # 否则读的人会把「只剩 1/10」当成「只发生了这么多次」。
                self._count("sampled")
                return Decision(keep=True, level=SUMMARY, sampled=True, why="sampled")
            return Decision(keep=False, level=SUMMARY, sampled=True, why="sampled")

        if self.over():
            return Decision(keep=False, level=SUMMARY, sampled=False, why="over_budget")
        return Decision(keep=True, level=SUMMARY, sampled=False, why="ok")


def _stamp(at: int) -> str:
    return f"{at // clock.DAY}"
