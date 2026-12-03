"""走一遍**刚被摊到活车上的真实免费乘客**：概览 → 进聊天 → 发一句 → 有回话。

    WALK_BASE=https://chatshare.tv WALK_DIR=/tmp/walks \
      BU_CDP_URL=http://127.0.0.1:9222 browser-use < tools/walk_spread_free.py

## 为什么单独走这一条

2026-10-16 用户定了「免费池均摊」的口径，随即把 107 个坐在**凭据已死的车**上的
真实免费乘客搬到了 5 辆活车上（每辆 22 人）。这件事的意义只有一个：**他们从
「完全用不了」变成「能用」**。而「能用」这三个字只能在页面上验 —— 库里席位绑对了
完全不代表这辆车能发出消息（历史上有过：库里一切正常，乘客看到的是未登录页）。

会话由 `stage_acceptance --free` 开，挑的**就是刚搬过去的真人之一**（那条 SQL 按
「车是不是 active、票是不是老」排序）。所以这一趟走的不是铺出来的假票。
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.environ.get("WALK_TOOLS")
                or "/Users/Zhuanz/chat-mirror/carpool/tools")
import walklib                                              # noqa: E402

walklib.bind(globals())
LABEL = os.environ.get("WALK_LABEL", "free1")


def main() -> None:
    walklib.log_in(LABEL)

    body = open_page("/dashboard")                           # noqa: F821
    walklib.check("免费乘客进得了概览", "免费席位" in body or "进入聊天" in body,
                  "页面上既没有卡片也没有入口就说明他没进去")
    walklib.check("页面上没有「这辆车的号暂时不可用」",
                  "暂时不可用" not in body)
    walklib.check("概览上有进入聊天的入口", "进入聊天" in body)

    seconds = walklib.enter_chat()
    walklib.check("点得进聊天（能看到输入框）", walklib.composer_found(),
                  f"{seconds:.1f}s" if seconds else "等不到输入框")

    if walklib.composer_found():
        spoke = walklib.send("Reply with exactly one word: pong")
        reply = walklib.wait_for_reply(90)
        walklib.check("发得出并且有回话", "pong" in reply.lower(),
                      f"首字 {spoke:.1f}s，回复 {reply[:40]!r}")
    raise SystemExit(walklib.summary())


def open_page(path: str) -> str:
    walklib.goto(path)
    walklib.settle(1.2)
    return walklib.text()


main()
