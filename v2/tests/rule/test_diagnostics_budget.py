"""日志预算的规则层测试（方案 7.6 约束二）。

倒推出来的数：验收日 11.5 小时写了 330MB 诊断日志，照这个速度 7 天就是 4.7GB，
而这台机器只剩 9.4GB，还要放数据库、备份和发布包。所以给日志的硬预算是
**7 天 1.5GB，每天约 200MB**。

这一层测的核心只有一句话：**超过上限要有明确行为，不是静默丢弃**。
「看不到日志」和「没有故障」是两件事。
"""
import asyncio

import pytest

from chatshare import clock
from chatshare.diagnostics.budget import FULL, SUMMARY, Budget
from chatshare.diagnostics.pipeline import Pipeline
from chatshare.diagnostics.store import Event, Store

FIXED = 1_790_000_000
DAY = clock.DAY


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "logs", retain_days=7)


@pytest.fixture
def pipe_of(store):
    """造一个小预算的管道，测试不必真的写 200MB。"""
    def _make(*, daily_bytes=1_000_000, **kw):
        return Pipeline(store, Budget(daily_bytes=daily_bytes, **kw))
    return _make


def turn(outcome="succeeded", **kw):
    return Event(kind="turn", at=FIXED, user_id="u_1", account_id="a_1", feature="chat",
                 outcome=outcome, **kw)


# ---------------------------------------------------------------- 记多少


def test_正常请求只记摘要失败记完整():
    """方案 7.6 约束二的第一条，也是省磁盘最有效的一条。"""
    budget = Budget(daily_bytes=1_000_000)

    assert budget.decide(turn("succeeded"), at=FIXED).level == SUMMARY
    assert budget.decide(turn("failed"), at=FIXED).level == FULL
    assert budget.decide(turn("unknown"), at=FIXED).level == FULL


def test_已离开和用户取消只记摘要():
    """这两种不算故障（设计 7.4），不需要完整细节——「已离开」尤其量大。"""
    budget = Budget(daily_bytes=1_000_000)

    assert budget.decide(turn("left"), at=FIXED).level == SUMMARY
    assert budget.decide(turn("cancelled"), at=FIXED).level == SUMMARY


def test_后台任务这类关键事件记完整():
    """不看 outcome 也要留细节的一类（方案 7.6 约束一提到关键事件）。"""
    budget = Budget(daily_bytes=1_000_000)
    event = Event(kind="job", at=FIXED, user_id="u_1", outcome="succeeded")

    assert budget.decide(event, at=FIXED).level == FULL


# ---------------------------------------------------------------- 超预算


def test_超预算时丢掉的是摘要():
    """**不是静默丢弃**：返回 keep=False，并且计数（计数在管道那边）。"""
    budget = Budget(daily_bytes=10)
    budget.charge(10, at=FIXED)
    assert budget.over()

    decision = budget.decide(turn("succeeded"), at=FIXED)

    assert decision.keep is False
    assert decision.why == "over_budget"


def test_超预算时失败记录不丢只把细节舍掉():
    """一条失败都不记的日志是没用的：事保留，细节可以舍。"""
    budget = Budget(daily_bytes=10)
    budget.charge(10, at=FIXED)

    decision = budget.decide(turn("failed", detail="上游 429"), at=FIXED)

    assert decision.keep is True
    assert decision.level == SUMMARY      # 只降级，不丢
    assert decision.why == "trimmed"
    assert budget.counts()["trimmed"] == 1


def test_额度用完之前正常记录不受影响():
    budget = Budget(daily_bytes=1000)
    budget.charge(999, at=FIXED)

    assert budget.decide(turn("succeeded"), at=FIXED).keep is True
    assert budget.remaining() == 1


def test_记账按实际字节():
    budget = Budget(daily_bytes=1000)

    budget.charge(120, at=FIXED)
    budget.charge(80, at=FIXED)

    assert budget.spent() == 200
    assert budget.remaining() == 800


def test_跨天额度清零():
    """按 UTC 日算，和日志文件的轮转粒度一致。"""
    budget = Budget(daily_bytes=10)
    budget.charge(10, at=FIXED)
    assert budget.decide(turn("succeeded"), at=FIXED).keep is False

    assert budget.decide(turn("succeeded"), at=FIXED + DAY).keep is True
    assert budget.spent() == 0


def test_进程重启后预算接着今天已经写掉的算(store, frozen_time):
    """每天 200MB 是**硬**预算：重启一次就重新发一遍额度，等于没有预算。"""
    store.append_many(["x" * 200], at=FIXED)
    budget = Budget(daily_bytes=150)

    Pipeline(store, budget)                   # 相当于进程重启后重新建管道

    assert budget.spent() == 201              # 200 字节 + 换行
    assert budget.decide(turn("succeeded"), at=FIXED).keep is False


# ---------------------------------------------------------------- 采样


def test_高频重复的事件只留样():
    """「进入聊天」「历史读取」这类一天几万条，留全了没有意义。"""
    budget = Budget(daily_bytes=1_000_000, sample_after=5, sample_every=5)
    decisions = [budget.decide(turn("succeeded", reason="历史读取"), at=FIXED)
                 for _ in range(20)]

    kept = [item for item in decisions if item.keep]

    assert len(kept) == 8                  # 前 5 条全留，之后每 5 条留 1 条（6/11/16）
    assert sum(1 for item in kept if item.sampled) == 3
    assert sum(1 for item in decisions if not item.keep) == 12
    assert budget.counts()["sampled"] == 3  # 写下去的那几条标着「这是采样」


def test_丢掉的条数由管道统计不由预算重复统计():
    """一件事实只有一个记账的地方。两边都记会互相翻倍（这里守着别改回去）。"""
    budget = Budget(daily_bytes=1_000_000, sample_after=2, sample_every=5)

    for _ in range(10):
        budget.decide(turn("succeeded", reason="探测"), at=FIXED)

    assert budget.counts() == {"sampled": 2}   # 只有「写下去的长什么样」
    assert budget.take_counts() == {"sampled": 2}
    assert budget.counts() == {}                # 取出即清零


def test_失败永远不被采样():
    """采样只作用于正常请求：失败次数是告警信号（设计 7.4），不能被采样打散。"""
    budget = Budget(daily_bytes=1_000_000, sample_after=2, sample_every=2)

    decisions = [budget.decide(turn("failed", reason="上游 429"), at=FIXED) for _ in range(30)]

    assert all(item.keep and item.level == FULL and not item.sampled for item in decisions)
    assert budget.counts() == {}


def test_采样写进日志时标明了(store, pipe_of):
    """「在日志里标明这是采样数据」——读的人要能看出只剩 1/5 被记下来。"""
    pipe = pipe_of(daily_bytes=1_000_000, sample_after=2, sample_every=5)

    async def scenario():
        for _ in range(6):
            pipe.emit(turn("succeeded", reason="历史读取"))
        await pipe.flush()

    run(scenario())

    sampled = [line for line in store.path_for(FIXED).read_text().splitlines()
               if '"sampled":true' in line]
    assert len(sampled) == 1
    assert len(store.recent("u_1", limit=10)) == 3   # 前两条 + 采样的那一条
    assert pipe.stats().sampled == 1


# ---------------------------------------------------------------- 丢了多少有记录


def test_丢弃的条数写进日志里并查得出来(store, pipe_of):
    """**「看不到日志」和「没有故障」是两件事**（方案 7.6 约束二）。

    所以丢弃不是只在内存里计数：它写进日志本身，事后查日志的人能看到这一段缺了多少。
    """
    pipe = pipe_of(daily_bytes=1)

    async def scenario():
        pipe.emit(turn("succeeded", turn_id="t_first"))
        await pipe.flush()                 # 这一次落盘把额度用完了
        pipe.emit(turn("succeeded", turn_id="t_second"))
        pipe.emit(turn("succeeded", turn_id="t_third"))
        await pipe.flush()

    run(scenario())

    assert pipe.stats().dropped == 2
    assert store.dropped_counts()["budget"] == 2
    assert store.coverage().dropped == 2
    # 落盘的那一条还在，丢掉的没有变成空白
    assert len(store.recent("u_1", limit=10)) == 1


def test_一次丢弃只在自己那一段日志里记一遍(store, pipe_of):
    """空队列再落盘一次，不该把上一段的丢弃数再写一遍。"""
    pipe = pipe_of(daily_bytes=1)

    async def scenario():
        pipe.emit(turn("succeeded"))
        await pipe.flush()
        pipe.emit(turn("succeeded"))       # 超预算，丢掉并计数
        await pipe.flush()
        await pipe.flush()                 # 这一次没有新东西

    run(scenario())

    assert store.dropped_counts()["budget"] == 1


def test_采样和丢弃分开记(store, pipe_of):
    """「被采样」和「超预算丢掉」是两回事，混在一起就不知道磁盘是省下来的还是不够用。"""
    pipe = pipe_of(daily_bytes=1_000_000, sample_after=2, sample_every=5)

    async def scenario():
        for _ in range(6):
            pipe.emit(turn("succeeded", reason="探测"))
        await pipe.flush()

    run(scenario())

    counts = store.dropped_counts()

    assert counts["sampled"] == 1     # 写进去但标着采样
    assert counts["sampling"] == 3    # 采样没写的
    assert counts["dropped"] == 3
    assert "budget" not in counts     # 没超预算，不能算到「预算丢掉」头上
