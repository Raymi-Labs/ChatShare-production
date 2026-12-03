"""同一个号上两个席位，各自的侧栏里到底有哪些会话——串了的那一条是谁的。

判据 7 的实质是「同号不同席位互相看不见」。走查报的「串了 1 条」还没有名字，
这份把它点出来：以 mix1 发一条、mix2 发一条，然后交叉比对两边的侧栏清单，
并**把两边都出现的那条的标题打出来**——标题就能认出它本来该是谁的。

只打 id 的前 8 位（id 是内容标识，不是凭据）与标题。
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.join(os.getcwd(), "tools"))
import walklib                                                    # noqa: E402
from walklib import enter_chat, log_in, sidebar_items, send        # noqa: E402

walklib.bind(globals())


def dump(label: str) -> dict[str, str]:
    """进这个人，看侧栏，发一条，再看侧栏。返回最新清单 {id: 标题}。"""
    log_in(label)
    took = enter_chat()
    print(f"\n=== {label}  进聊天 {took:.1f}s")
    if took <= 0:
        return {}
    before = {str(i.get("id")) for i in sidebar_items() if i.get("id")}
    first = send("隔离核查：只回一个字。")
    print(f"    发送: {'首字 %.1fs' % first if first > 0 else '没有回复'}")
    time.sleep(9)
    items = sidebar_items()
    seen = {str(i.get("id")): str(i.get("title"))[:24] for i in items if i.get("id")}
    fresh = [cid for cid in seen if cid not in before]
    print(f"    侧栏 {len(seen)} 条，其中**这次新出现的** {len(fresh)} 条: "
          + ", ".join(c[:8] for c in fresh[:4]))
    for cid in fresh[:2]:
        print(f"      新的: {cid[:8]}  标题「{seen[cid]}」")
    return seen


a = dump("mix1")
time.sleep(6)
b = dump("mix2")

both = set(a) & set(b)
print(f"\nmix1 {len(a)} 条、mix2 {len(b)} 条，**两边都出现 {len(both)} 条**")
for cid in both:
    print(f"    重合 {cid[:8]}  标题「{a[cid]}」")
