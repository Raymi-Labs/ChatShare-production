"""上游一直不出字：到点**明确报错**，不留空白回复。

规格是 `docs/design-v2/09-testing.md` §84：「上游一直不出字 → 60 秒后明确报错
（推理类 180 秒），**不留空白回复**」。

## 这一条是换了三次机制才走通的，前三次都记在 `app.py` 里

前三次都想在**我们这一侧**把那一发掐掉，三次都被上游客户端挡回来：

  1. `asyncio.wait_for(iterator.__anext__(), timeout=…)`：到点后又等了整整三秒
     才放行（`wait_for` 超时要等内层取消完成）；
  2. `await upstream.close()`：同样打不断那次挂着的读取；
  3. 队列 + `Queue.get(timeout=…)`（纯 asyncio，取消必然即刻生效）：**没机会响**——
     时间线显示那段停顿发生在 `open()` **里面**，流还没建立。

真正的机制是**库里自己的读超时**：`AsyncSession(timeout=…)` 本来就是 read
timeout（现有的 300 秒就是它），所以给这一发传 60/180，到点由客户端自己报错，
镜像把它变成一个明确的 504。**能掐断上游的，只有上游自己的客户端。**
"""
from __future__ import annotations

import json

from mirror import app

SEND = "/backend-api/f/conversation"


def test_推理类的期限更长():
    """60 / 180 两个数不是随手定的：推理类的第一字本来就慢，用 60 秒去卡它，
    会把一次**正常的**慢生成掐掉——那比原来的一直等更坏。

    分辨办法只有请求体里那个模型名（客户端给的字符串），所以这里量的是
    「认得出 / 认不出」两种输入各自拿到哪个数。
    """
    def deadline(model):
        return app._send_timeout(json.dumps({"model": model}).encode())

    assert deadline("auto") == app.SEND_TIMEOUT_SECONDS
    assert deadline("gpt-6-thinking") == app.REASONING_SEND_TIMEOUT_SECONDS
    assert deadline("research") == app.REASONING_SEND_TIMEOUT_SECONDS
    assert deadline("") == app.SEND_TIMEOUT_SECONDS
    # 解析不了的请求体不能把这一发打成「无期限」：给普通的那个数。
    assert app._send_timeout(b"not json") == app.SEND_TIMEOUT_SECONDS


async def test_上游不出字时明确报错_而不是留一个空白回复(proxy, monkeypatch, caplog):
    """**这一条量的是「明确报错」。**

    以前乘客那边是一个永远不填的气泡，一直等到 300 秒的套接字超时才由客户端
    显示自己的错误界面。现在到点就是我们回一个 504。
    """
    client, base, _, upstream = proxy
    from tests.conftest import as_seat

    upstream.stall_seconds = 3          # 上游三秒不吐第一个字节
    monkeypatch.setattr(app, "_send_timeout", lambda body: 1)   # 这一发的读超时一秒

    with caplog.at_level("WARNING"):
        answer = await client.post(f"{base}{SEND}", json={"messages": []},
                                   headers=as_seat("seat-1"))

    assert answer.status_code == 504, answer.text
    detail = answer.json()["detail"]
    assert "生成结果未知" in detail, "要给乘客一句人话，并说明结果未知"
    assert "刷新对话" in detail, "要告诉乘客先查状态，避免重复发送"
    assert any("gave up after" in r.message for r in caplog.records), \
        "超时要留痕：日志给「刚才那次为什么没回复」，结局给业务站的请求号"

    # **名额要还回来。** 放弃的那一发在后台还会跑完，但它占的那个名额此刻就该
    # 交回去——不交的话，这个席位从此永久少一个并发额度，而那是比「多等一会儿」
    # 严重得多的后果。
    from mirror.app import sends as live
    assert live.in_flight("acc-test/seat-1") == 0


async def test_正常的那一发不受超时影响(proxy):
    """超时是**读**超时：只要上游一直在发，多长都不该被打断。

    这条和上一条是一对：上一条钉「卡住要报错」，这条钉「正常的不许被误报」。
    少了这一条，一个把超时设得过短的实现（比如把秒当成毫秒）会全绿，
    而线上每一次稍慢的回复都会失败。
    """
    client, base, _, upstream = proxy
    from tests.conftest import as_seat

    upstream.stall_seconds = 0.0
    answer = await client.post(f"{base}{SEND}", json={"messages": []},
                               headers=as_seat("seat-1"))
    assert answer.status_code == 200
    assert b"world" in answer.content, "正常的回复要被完整转出去"
