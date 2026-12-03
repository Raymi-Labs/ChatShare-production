"""量一条真机的聊天路径：进入、发送到首字、开历史。

    WALK_SID=<会话 id> MEASURE_COLD=1 MEASURE_ROUNDS=3 browser-use < tools/measure_chat.py
    WALK_SID=<会话 id> MEASURE_ROUNDS=10 MEASURE_REST=25 browser-use < tools/measure_chat.py

两组分开量，因为判据里就是分开写的：**冷启 3 次 + 热启 10 次**。
冷启那一组把缓存关掉（`MEASURE_COLD=1`），热启那一组让它正常用缓存。

这一份**只量，不判定**——判据在 `docs/V3-GOAL-FULL.md` 里（进入聊天代理
p75 ≤ 3s、直连 ≤ 8s；发送到首字 p75 ≤ 5s；开历史 ≤ 3s；冷加载 ≤ 8MB；
侧栏「请求过于频繁」0 次）。原始的每一次测量都打出来，因为**结论会过期，
而原始数据不会**：以后有人问「当时是多少」，要答得出来。

## 一条硬约束：不要连打

上游对文档有软限流（同一个号连打几发，第二发会变成未登录页）。所以这一份
**每一轮之间要静置**，而且轮数写在参数里（默认 3 轮）。把「连打 20 发」
当成样本，量出来的是限流，不是性能。

## 量的是墙上时间

进入聊天的 p75 是从**点下去**到**能打字**，中间包含跨太平洋的往返——那是
乘客真正感觉到的东西。应用处理耗时（不含网络）另有一份：`tools/bench.py`。

## 为什么用 `walklib`

这一份原来自己写了一套「找到按钮 → 取坐标 → 点」的代码，而它比 `walklib`
里那份少了两件事：**滚进视野**和**激活标签**。少了之后的表现是「点了没反应」：
`document.querySelector(...).click()` 在手工排查时能点动，而按坐标点一个在
视野外的元素**什么都不会发生**——量出来 0 个样本，看起来像站点慢。
（2026-10-15 就是这么浪费了一轮。）
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.getcwd(), "tools"))
import walklib                                                    # noqa: E402
from walklib import enter_chat, log_in_sid, send, text, value      # noqa: E402

walklib.bind(globals())

REST_SECONDS = float(os.environ.get("MEASURE_REST", "20"))
ROUNDS = int(os.environ.get("MEASURE_ROUNDS", "3"))
COLD = os.environ.get("MEASURE_COLD") == "1"

PROMPT = "这一条是性能测量，请回一个字。"

results: dict[str, list[float]] = {"enter": [], "first_token": [], "history": []}
bytes_seen: list[dict] = []


def transferred() -> dict:
    """这一页的重量：文档 + 它拉下来的资源，**两个口径都给**。

    `transferSize` 用不了：实测这一页 250 条资源**全部**是 0，同源的也是——
    浏览器对经过 service worker 的资源不在页面时间线上记线上字节。报得出来的
    是 `encodedBodySize`：资源压缩后的大小，正是「这一页有多重」，而且不随缓存
    命中而变（缓存命中也照样报它本身的大小）。

    两个口径分开，是因为判据 4 的历史里出现过两个数、差了一倍：

      * **文档 + 它拉下来的静态资源**（脚本/样式/字体/图片）＝ 可与
        「官网同页 ~7.6 MB」比较的那个；
      * 再加上运行时的接口响应。聊天页的接口响应加起来 0.00 MB，所以两者
        在这里相等——但把它们混为一谈的那次，结论是「4.56 MB」而实际整页
        是 7.88 MB（当时只数了文档直接引用的 17 个 js/css，漏了按需拉的 chunk）。
    """
    got = value("""(() => {
        const rs = performance.getEntriesByType('resource');
        const nav = performance.getEntriesByType('navigation')[0] || {};
        const kinds = ['script', 'link', 'css', 'img', 'image', 'font',
                       'other', 'beacon', 'iframe'];
        const sum = f => rs.reduce((n, r) => n + (r[f] || 0), 0);
        const statics = rs.filter(r => kinds.includes(r.initiatorType || 'other'))
                          .reduce((n, r) => n + (r.encodedBodySize || 0), 0);
        return JSON.stringify({
            document: nav.encodedBodySize || 0,
            statics: Math.round(statics),
            all: Math.round(sum('encodedBodySize')),
            entries: rs.length});
    })()""")
    try:
        got = json.loads(got or "{}")
    except ValueError:
        got = {}
    document = int(got.get("document") or 0)
    return {
        # 判据那一栏数的就是这一个（含文档）。
        "load": document + int(got.get("statics") or 0),
        "all": document + int(got.get("all") or 0),
        "entries": int(got.get("entries") or 0),
    }


def measure_history(seconds: float = 60.0, deep_link: bool = False) -> float | None:
    """开一条**旧的**对话，量到它的消息出现。

    两条路要分开量，因为它们是两件事：

      * **在 SPA 里点侧栏**（默认）：真实用户的动作，页面已经启动好了，只是
        取一次对话。
      * **直接打开 `/c/<id>`**（`deep_link=True`）：收藏夹、邮件链接、刷新，
        要重新拉一次文档——判据 3 里「深链接」那一条说的是它。
    """
    if deep_link:
        conv = walklib.conversation_id()
        if not conv:
            return None
        started = time.monotonic()
        # 对话在**镜像**那个域上；写成相对路径会落到业务站的 /c/... 上。
        walklib.goto(f"{walklib.CHAT}/c/{conv}")
        got = walklib.wait_for(
            "document.querySelectorAll('[data-message-author-role=\"assistant\"]')"
            ".length > 0", seconds)
        return None if got is None else time.monotonic() - started

    # 侧栏里挑一条**不是当前这条**的对话。取最旧的一条：它一定是别人（或者
    # 更早的自己）发过的历史，而不是刚发出去的那条。
    items = walklib.sidebar_items()
    if len(items) < 2:
        return None
    title = str(items[-1].get("title") or "").strip()
    if not title:
        return None
    started = time.monotonic()
    if not walklib.click_by_text(title):
        return None
    got = walklib.wait_for(
        "document.querySelectorAll('[data-message-author-role=\"assistant\"]')"
        ".length > 0", seconds)
    return None if got is None else time.monotonic() - started


def main() -> None:
    sid = os.environ["WALK_SID"]
    print(f"这一组是{'冷启（缓存禁用）' if COLD else '热启（缓存正常）'}，"
          f"{ROUNDS} 轮，每轮之间静置 {REST_SECONDS:.0f}s")
    # **先清掉上一轮留下的聊天标签。** 一个 SPA 标签就是一个在后台轮询的
    # 客户端，量的时候它和被测的那一个抢上游——见 `walklib.close_others`。
    print(f"关掉了 {walklib.close_others()} 个遗留的聊天标签")
    log_in_sid(sid)                     # 设 cookie；缓存先关掉（登录态不能被缓存骗）

    # **先带着 cookie 冷走一遍**：缓存里可能躺着一份**匿名的** /dashboard
    # 重定向（上一次没登录时的访问留下的），热启那一组会一直拿到它、一直被
    # 弹回登录页——那量的是缓存，不是性能。
    walklib.goto("/dashboard")
    walklib.settle(2.0)
    cdp("Network.setCacheDisabled", cacheDisabled=COLD)

    for round_no in range(ROUNDS):
        value("performance.clearResourceTimings()")
        took = enter_chat()             # 里面自己会先回概览再点
        if took <= 0:
            print(f"第 {round_no + 1} 轮：进不去，样本停在这里")
            break
        results["enter"].append(took)
        bytes_seen.append(transferred())
        print(f"第 {round_no + 1} 轮：进入聊天 {took:.2f}s，"
              f"这一页 {bytes_seen[-1]['load'] / 1024 / 1024:.2f} MB"
              f"（窄口径，{bytes_seen[-1]['entries']} 条资源；"
              f"含接口 {bytes_seen[-1]['all'] / 1024 / 1024:.2f} MB）")

        first = send(PROMPT)
        if first > 0:
            results["first_token"].append(first)
            print(f"第 {round_no + 1} 轮：发送到首字 {first:.2f}s")
        else:
            print(f"第 {round_no + 1} 轮：90 秒内没等到回复")

        history = measure_history()
        if history is not None:
            results["history"].append(history)
            print(f"第 {round_no + 1} 轮：重开这条对话 {history:.2f}s")
        else:
            print(f"第 {round_no + 1} 轮：重开这条对话没等到消息")

        # 侧栏限流：判据是 0 次。
        if "请求过于频繁" in text() or "Too many requests" in text():
            print("!! 侧栏出现了「请求过于频繁」——这一条判据是 0 次")

        if round_no + 1 < ROUNDS:
            time.sleep(REST_SECONDS)

    print()
    print(json.dumps({"cold": COLD, "measurements": results,
                      "cold_load_mb": [round(b["load"] / 1024 / 1024, 2)
                                       for b in bytes_seen],
                      "cold_load_mb_all": [round(b["all"] / 1024 / 1024, 2)
                                           for b in bytes_seen]},
                     ensure_ascii=False, indent=2))
    for name, values in results.items():
        if values:
            ordered = sorted(values)
            p75 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.75))]
            print(f"{name}: {len(values)} 次，中位 {ordered[len(ordered) // 2]:.2f}s，"
                  f"p75 {p75:.2f}s，最大 {ordered[-1]:.2f}s")


main()
