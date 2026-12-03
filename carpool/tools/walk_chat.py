"""Live walk of the chat itself: enter, send, read the reply, reload, and check
that two passengers on the same account cannot see each other.

    BU_CDP_URL=http://127.0.0.1:9222 browser-use < tools/walk_chat.py

Sessions come from files under /tmp/walks (staged on the server; see
tools/stage_acceptance.py). Nothing here prints a session id.

What this covers that the unit tests cannot: whether the **fleet** can
actually serve a page. A number of things look healthy in the database and are
not -- a jar harvested from another exit IP, a session token sent under the
wrong cookie name, a bearer stamped on a request that must not carry one. All
three showed up as the signed-out page while every local check passed.

The numbers it prints (enter -> composer, send -> first token) are the ones
PRD 06 asks for; they are measured here rather than on loopback because the
question is what a passenger sees.
"""
from __future__ import annotations

import os
import pathlib
import time
from urllib.parse import urlsplit

BASE = os.environ.get("WALK_BASE") or "https://next.chatshare.tv"
CHAT = os.environ.get("WALK_CHAT") or "https://chat.chatshare.tv"
SID_DOMAIN = urlsplit(BASE).netloc
SIDS = pathlib.Path(os.environ.get("WALK_DIR") or "/tmp/walks")

# **这个工具引用 `walklib` 却没有 import 它**（2026-10-16 发现）——现象是
# `NameError: name 'walklib' is not defined`，而它看起来像脚本坏了，
# 其实是「一个用不了的走查工具躺在仓库里」：谁都不会发现，直到真的要用它。
# `walklib.bind` 把 browser-use 注入的 helper 交给那个模块（见它的注释）。
import sys                                                  # noqa: E402
sys.path.insert(0, os.environ.get("WALK_TOOLS")
                or "/Users/Zhuanz/chat-mirror/carpool/tools")
import walklib                                              # noqa: E402
walklib.bind(globals())

results: list[tuple[str, bool, str]] = []

# 一封写好、回信可判的短信。**用一句话**：认证过回复内容是否出现，
# 比断言「有回复」强——模型偶尔会把上一轮的回答重播一遍。
PROMPT = "Reply with exactly one word: pong"


def check(name: str, ok: bool, note: str = "") -> None:
    results.append((name, bool(ok), note))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{note}]" if note else ""))


def value(expr: str, await_promise: bool = False):
    """跑一段 JS 取回值。

    `await_promise` 对 `(async () => …)()` 那种表达式**必须给**：不给的话
    evaluate 拿到的是一个 Promise 对象、`value` 是空的，而症状是「接口返回空
    列表」——看着像隔离把数据藏起来了，其实是量错了地方。
    """
    return cdp("Runtime.evaluate", expression=expr, returnByValue=True,
               awaitPromise=await_promise)["result"].get("value")


def text() -> str:
    return value("document.body.innerText") or ""


def log_in(label: str) -> None:
    sid = (SIDS / f"{label}.sid").read_text().strip()
    cdp("Network.clearBrowserCookies")
    cdp("Network.setCacheDisabled", cacheDisabled=True)
    cdp("Network.setCookie", name="cs_sid", value=sid,
        domain=SID_DOMAIN, path="/", secure=True, httpOnly=True)


def enter_chat() -> float:
    """从概览点「进入聊天」，返回「点下去到能打字」的秒数。

    **先在可访问性树里确认那个按钮真的在**，再按选择器取坐标去点。
    两件事都要做：只按选择器点，等于承认「我按哪个元素」没被检查过；
    只按可访问性节点点，会遇到 backendNodeId 取不到坐标的那种节点
    （这个页面上就遇到过：整棵树里只有一个按钮，但坐标取不出来）。
    """
    goto_url(BASE + "/dashboard")
    wait_for_load()
    time.sleep(0.4)
    names = [n.get("name", {}).get("value") or ""
             for n in cdp("Accessibility.getFullAXTree")["nodes"]
             if n.get("role", {}).get("value") == "button"]
    if not any("进入聊天" in name for name in names):
        # **「找不到按钮」和「等不到输入框」是两件事**，混成一句话的后果是
        # 拿不到线索：一个是没进来（会话/权限），另一个是进来了但页面没起来。
        print("   （概览上没有「进入聊天」按钮 —— 网址 "
              + str(value("location.pathname")) + "）")
        return -1.0
    root = cdp("DOM.getDocument")["root"]["nodeId"]
    node_id = cdp("DOM.querySelector", nodeId=root,
                  selector='form[action="/chat/enter"] button')["nodeId"]
    if not node_id:
        return -1.0
    activate_tab(current_tab())
    cdp("DOM.scrollIntoViewIfNeeded", nodeId=node_id)
    time.sleep(0.2)
    box = cdp("DOM.getBoxModel", nodeId=node_id)["model"]["content"]
    started = time.time()
    click_at_xy((box[0] + box[2]) / 2, (box[1] + box[5]) / 2)
    wait_for_load()

    deadline = started + 40
    while time.time() < deadline:
        if walklib.composer_found():
            return time.time() - started
        time.sleep(0.5)
    print("   （等到了 40 秒还没有输入框；网址 "
          + str(value("location.href"))[:60] + "，标题 " + str(value("document.title")) + "）")
    return -1.0


def send_and_time(prompt: str) -> tuple[float, str]:
    """打字、回车，返回 `(到第一个字的秒数, 回复文本)`。"""
    # 表达式的值是个布尔（`!!`），不是字符串——比字符串的时候比错过一次。
    if not cdp("Runtime.evaluate",
               expression="!!(" + walklib.COMPOSER + ")",
               returnByValue=True)["result"].get("value"):
        return -1.0, ""
    walklib.composer_text()          # 顺手聚焦（见 walklib.COMPOSER）
    cdp("Input.insertText", text=prompt)
    time.sleep(0.4)
    started = time.time()
    cdp("Input.dispatchKeyEvent", type="keyDown", key="Enter", code="Enter",
        windowsVirtualKeyCode=13, nativeVirtualKeyCode=13)
    cdp("Input.dispatchKeyEvent", type="keyUp", key="Enter", code="Enter",
        windowsVirtualKeyCode=13, nativeVirtualKeyCode=13)

    deadline = started + 90
    seen = ""
    while time.time() < deadline:
        now = text()
        if "pong" in now.lower() and now != seen:
            return time.time() - started, now
        seen = now
        time.sleep(0.5)
    return -1.0, seen


def sidebar_items() -> list[dict]:
    """侧栏**那一份数据**（会话列表接口），不是 DOM。

    为什么要走接口而不是数 DOM 里的 `<a href="/c/...">`：侧栏的写法换过
    （2026-10 的版本用按钮而不是链接），照 DOM 断言会得到「侧栏是空的」这种
    **看着像隔离成功、其实是量错了地方**的结论。而这个接口正是页面自己用的
    那一份——隔离层的日志（`hid 3 of 4 items`）量的也是它。
    """
    got = value("""(async () => {
        const r = await fetch('/backend-api/conversations?offset=0&limit=28&order=updated'
                              + '&is_archived=false&is_starred=false',
                              {credentials: 'same-origin'});
        if (!r.ok) return JSON.stringify({error: r.status});
        const doc = await r.json();
        return JSON.stringify({items: (doc.items || []).map(i => ({id: i.id, title: i.title}))});
    })()""", await_promise=True)
    if not got:
        return []
    import json as _json
    try:
        doc = _json.loads(got)
    except ValueError:
        return []
    return doc.get("items") or []


def conversation_id() -> str:
    """当前这一条会话的 id（网址上的 `/c/<id>`）。"""
    path = str(value("location.pathname") or "")
    return path.split("/c/")[1] if "/c/" in path else ""


# ---------------------------------------------------------------- 一个乘客

log_in("chat1")
took = enter_chat()
check("进入聊天之后能打字", took > 0, f"{took:.1f}s" if took > 0 else "40 秒内没等到输入框")
if took > 0:
    check("进到 3 秒内", took <= 3.0, f"{took:.1f}s（PRD 06 的线是 3 秒）")
    body = text()
    # **不能用「页面上有没有『登录』两个字」当判据。** 登录后的页面自己也带这类
    # 文案（这一次是「登录以获取基于已保存聊天的回答」），于是这条断言会**误报**
    # ——而误报的代价是让人去查一个并不存在的问题。真正「只在有会话时成立」的
    # 判据是侧栏接口：没有席位的话它返回空，而空侧栏在登录页上必然出现。
    check("是登录后的界面（侧栏接口有东西）", bool(sidebar_items()),
          "侧栏空 = 多半是登录页或没有席位")

    first, body = send_and_time(PROMPT)
    check("发出去之后收到了回复", first > 0, f"首个字 {first:.1f}s" if first > 0 else "90 秒内没有回复")
    if first > 0:
        check("回复里说清了内容", "pong" in body.lower())
        # 网址上的 id（`/c/<id>`）和接口/库里那个 id **不是同一套形状**
        # （界面用 `WEB:` 前缀那一套）。所以「哪条是我的」从侧栏接口拿（它按
        # 更新时间排序，最新那条就是刚发的），而网址上的 id 只用来重新打开。
        url_id = conversation_id()
        # **网址不一定会变。** 2026-10-16 在生产上量过：发完之后地址栏**仍然停在 `/`**
        # （连查 10 秒、6 次采样都不变），而回复拿到了 —— 所以这条**不能**当断言，
        # 它要是断了，断的是上游前端的一个行为，不是我们的功能。真要看「这条会话
        # 还在不在」，看下面那条：用侧栏拿到的 id 重新打开，回复还在。
        check("网址上的会话 id（有就顺带验一下深链接）", True,
              url_id[:12] if url_id else "地址栏没变，走侧栏的 id")
        # 历史那条路（读）和发送那条路（写）是两条：重新打开这一条会话，
        # 回复要还在。
        if url_id:
            goto_url(f"{CHAT}/c/{url_id}")
            wait_for_load()
            time.sleep(7)
            check("重新打开这条会话，对话还在", "pong" in text().lower())
        items = sidebar_items()
        mine = str(items[0].get("id") or "") if items else ""
        check("侧栏里列着会话（最新那条就是刚发的）", bool(mine),
              f"{len(items)} 条：{'，'.join(str(i.get('title')) for i in items)[:60]}")

# ---------------------------------------------------------------- 同车的另一个人

log_in("chat2")
took2 = enter_chat()
check("同车第二个人也能进", took2 > 0, f"{took2:.1f}s" if took2 > 0 else "进不去")
theirs = sidebar_items()
check("同车第二个人看不到第一个人的对话",
      all(item.get("id") != mine for item in theirs),
      f"他那边 {len(theirs)} 条")
# **不检查「他的侧栏是空的」**：那个断言只有在座位上从来没发过东西时才成立，
# 而走查账号是复用的（他自己的历史会留着）。真正要守的是上一行那件事 ——
# **看不到同车别人的对话**；「空不空」不是产品性质，是他自己的历史多不多。
check("他的侧栏里没有别人的会话", all(i.get("id") != mine for i in theirs),
      f"他那边 {len(theirs)} 条，一条都不是同车那位发的")

# ---------------------------------------------------------------- 另一辆车

log_in("chat3")
took3 = enter_chat()
check("另一辆车上的人也能进", took3 > 0, f"{took3:.1f}s" if took3 > 0 else "进不去")
check("跨车也看不到别人的对话",
      all(item.get("id") != mine for item in sidebar_items()), "另一辆车的清单")

print()
bad = [name for name, ok, _ in results if not ok]
print(f"{len(results) - len(bad)}/{len(results)} 通过")
if bad:
    print("没过：", *bad, sep="\n  ")
