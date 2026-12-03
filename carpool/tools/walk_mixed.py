"""判据 7 的真机走查：混车与跨号隔离。

    cd carpool && BU_CDP_URL=http://127.0.0.1:9222 browser-use < tools/walk_mixed.py

铺的局面（`carpool.stage_acceptance stage --mixed`）：

    号 A： mix1（3 人车，seat-1）· mix2（5 人车，seat-2）· mix3（5 人车，seat-3）
    号 B： mix4（5 人车，seat-1）
    号 C： mix5（5 人车，seat-1）

要验的四件事，一条一条对应判据 7：

  1. **一辆车上同时有 3 人车和 5 人车的乘客**——A 车上第一个人买的是 3 人车、
     第二三买的是 5 人车，三个人都进得去。
  2. **他们互相看不见**——每个人侧栏里只有自己发出来的那一条，五个人的清单
     两两不相交。
  3. **第 4 个人分到别的号**——A 车的上限是车上最小的车型（3），坐满三个之后
     再有人来必须去别的号（这是分座规则，铺场时就把 mix4 放在 B 上，这里验的是
     「A 上确实只有三个人，且他们在库里是同车不同席位」）。
  4. **两个号上同一个席位号是两个人**——A 的 seat-1 是 mix1，B 的 seat-1 是 mix4。

第 3、4 条是**库里的账**，浏览器看不到，所以走查之后要另跑一次
`stage_acceptance` 的自检（`--verify`）把那两张表打印出来对。这一份负责 1、2。
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.getcwd(), "tools"))
import walklib
                                                             # noqa: E402
from walklib import (check, enter_chat, log_in, send, sidebar_after_send,  # noqa: E402
                     sidebar_items, summary)

walklib.bind(globals())

USERS = [
    ("mix1", "3 人车 · 号 A seat-1"),
    ("mix2", "5 人车 · 号 A seat-2"),
    ("mix3", "5 人车 · 号 A seat-3"),
    ("mix4", "5 人车 · 号 B seat-1"),
    ("mix5", "5 人车 · 号 C seat-1"),
]

WHISPER = "只回一个词：pong"

listed: dict[str, set[str]] = {}      # 这个人侧栏**能看见**的会话 id
created: dict[str, str] = {}          # 这个人这一次**发出来**的那一条


def run(label: str, who: str) -> None:
    log_in(label)
    took = enter_chat()
    check(f"{label} 进得去（{who}）", took > 0, f"{took:.1f}s" if took > 0 else "进不去")
    if took <= 0:
        return
    before = {str(item.get("id")) for item in sidebar_items() if item.get("id")}
    first = send(WHISPER)
    check(f"{label} 发得出消息", first > 0, f"首字 {first:.1f}s" if first > 0 else "没有回复")
    items = sidebar_after_send(next(iter(before), "")) if before else sidebar_items()
    ids = {str(item.get("id")) for item in items if item.get("id")}
    listed[label] = ids
    # 「我发的那一条」从**侧栏那份数据**里取：网址上的 `/c/<id>` 是界面那一套
    # 形状（`WEB:` 前缀），和接口/库里那个 id 不是一回事，拿它去比对永远对不上。
    # 但侧栏对刚发出的那条有几秒延迟，等不到就是**没等到的**——不能把发之前
    # 就在最上面的那条当成「我刚发的」，那是恒真的写法（2026-10-16 之前就是这样，
    # 于是它既抓不住任何变异，也让上面那句「串了 1 条」说不清是哪一条）。
    top = str(items[0].get("id")) if items and items[0].get("id") else ""
    fresh = bool(top) and top not in before
    created[label] = top if fresh else ""
    # 断言的是**这个人看得到自己的会话**，不是「一定多了一行」：客户端把消息发进
    # 已经打开的那条会话时，侧栏本来就不会多一行（上游决定这一发是新开一条还是
    # 接着写），拿它当失败会把上游的行为记成我们的缺陷。2026-10-16 实测：同一轮
    # 里 mix2/mix4/mix5 发了就多一行、mix1/mix3 没多——两件事都是对的。
    check(f"{label} 侧栏里看得到自己的会话", bool(ids),
          f"看到 {len(ids)} 条；"
          + ("最上面那条是新的" if fresh else "这一发接着写进已打开的那条，所以没多行"))


for label, who in USERS:
    run(label, who)
    time.sleep(6)          # 静置：连打会撞上上游的软限流，量出来的不是隔离

print()
# 两两不相交 —— 这就是「互相看不见」在数据上的说法。比的是**整份清单**，不是
# 「谁刚发的那一条」：一份清单就是这个人能看见的全部，同一辆车上两个人的清单
# 必须没有交集。比整份也更狠——漏一条就报一条，而且报的是能查的名字。
#
# 没进去的人不算（他没读到清单，那是没量到，不是「看不见」；拿没量到冒充通过
# 正是这一节以前出过的毛病）。他没进去这件事，上面那条「进得去」已经判过了。
for i, (label, _) in enumerate(USERS):
    for other, _ in USERS[i + 1:]:
        if label not in listed or other not in listed:
            skip = label if label not in listed else other
            print(f"   （{skip} 没进去，没得比）")
            continue
        shared = listed[label] & listed[other]
        detail = f"{label} {len(listed[label])} 条 / {other} {len(listed[other])} 条"
        if shared:
            detail += "；共有 " + "、".join(sorted(shared)[:3])
        check(f"{label} 与 {other} 的对话清单不相交", not shared, detail)

raise SystemExit(summary())
