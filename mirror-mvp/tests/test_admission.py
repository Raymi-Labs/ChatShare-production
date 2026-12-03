"""同一个席位上最多两条生成在飞（PRD Q55 / `docs/design-v2/01-architecture.md` §90）。

规格那句话里两个「上限」很容易读反，所以这里把两半都钉住：

    **限的是「同一个席位」**——一个人开一堆标签页，不该变成一堆并行压力压在
    同一个共享号上；
    **不限「同一个号」**——一辆车上三个人各自发一条，三条都合法。号的总并发
    在 2026-09 被取消过（beta83），PRD 没有要求恢复。

单元测试管记账，HTTP 那条管**它真的挂在流上**：释放若发生在响应头返回时，三条
并发发送会全部放行，而前两条的流还在跑——闸等于没有，而单元测试看不出来。
"""
from __future__ import annotations

import asyncio

from mirror import admission
from tests.conftest import ACCOUNT, as_seat

SEND = "/backend-api/f/conversation"


# ---------------------------------------------------------------- 记账本身


def test_同一个席位的第三条要被拒() -> None:
    sends = admission.Sends(limit=2)
    assert sends.acquire("acc/seat-1") is True
    assert sends.acquire("acc/seat-1") is True
    assert sends.acquire("acc/seat-1") is False, "第三条不该进来"
    assert sends.in_flight("acc/seat-1") == 2


def test_名额是逐席位的_不是逐号的() -> None:
    """一辆车上的两个人各自都有自己的两条。"""
    sends = admission.Sends(limit=2)
    for _ in range(2):
        assert sends.acquire("acc/seat-1")
        assert sends.acquire("acc/seat-2")
    assert sends.acquire("acc/seat-1") is False
    assert sends.acquire("acc/seat-2") is False
    assert sends.in_flight("acc/seat-3") == 0


def test_重复归还不会变成负数() -> None:
    """释放挂在流的 `finally` 上，那条路可能被走两遍（客户端断开 + 上游报错）。

    不幂等的话名额会变成负数，于是这个席位从此**能开出比上限更多的并发**——
    一个只在异常路径上出现的洞。
    """
    sends = admission.Sends(limit=1)
    assert sends.acquire("acc/seat-1")
    sends.release("acc/seat-1")
    sends.release("acc/seat-1")
    assert sends.in_flight("acc/seat-1") == 0
    assert sends.acquire("acc/seat-1") is True


# ---------------------------------------------------------------- 真的挂在流上


async def test_同席第三条并发发送被拒_而前两条照常(proxy):
    """**这一条是这个文件存在的理由。**

    三条同时发到同一个席位：两条 200、一条 429。如果释放挂在「响应头返回」上，
    三条都会是 200——而那个实现看起来完全正确，单元测试也全绿。
    """
    client, base, _, _ = proxy
    seat = as_seat("seat-1")
    answers = await asyncio.gather(*[
        client.post(f"{base}{SEND}", json={"messages": []}, headers=seat)
        for _ in range(3)
    ])
    codes = sorted(r.status_code for r in answers)
    assert codes == [200, 200, 429], codes
    refused = next(r for r in answers if r.status_code == 429)
    assert "在生成" in refused.json()["detail"]
    # **名额还回来了**：泄漏的话下一发会被永久拒掉，而这比拒绝第三条严重得多。
    from mirror.app import sends as live
    assert live.in_flight(f"{ACCOUNT}/seat-1") == 0


async def test_流跑完之后还能再发(proxy):
    """名额随流结束而归还，所以第二条**串行**发送是正常的。"""
    client, base, _, _ = proxy
    seat = as_seat("seat-1")
    first = await client.post(f"{base}{SEND}", json={"messages": []}, headers=seat)
    assert first.status_code == 200
    second = await client.post(f"{base}{SEND}", json={"messages": []}, headers=seat)
    assert second.status_code == 200, "串行发送不该被并发闸挡住"
