"""走查脚本共用的那一层：登录、点按钮、发消息、读侧栏。

**为什么抽出来**：`walk_chat.py`（一条聊天路径）和 `walk_mixed.py`（混车与跨号
隔离）量的是不同的东西，但前半段（拿会话进站、从概览点进聊天、把侧栏那份数据
读出来）一模一样。抄第二遍的代价不是多几十行，而是**两处会漂**：一处改了另一处
没改，然后两条走查对同一件事给出不同的结论。

这一层不带副作用，也不做判定：`check()` 只把结果记下来，谁跑谁决定算什么通过。
"""
from __future__ import annotations

import json
import os
import pathlib
import time
from urllib.parse import urlsplit

# 默认是**测试域名**；切换当天要用生产域名走一遍时，用环境变量覆盖
# （`WALK_BASE=https://chatshare.tv WALK_CHAT=https://chat.chatshare.tv`）。
# 会话 cookie 的域也跟着走——写死的话，切到生产域名之后登录态根本不会带上，
# 而现象是「进不去」，看起来像站点坏了。
BASE = os.environ.get("WALK_BASE") or "https://next.chatshare.tv"
CHAT = os.environ.get("WALK_CHAT") or "https://chat.chatshare.tv"
# 登录态（`cs_sid`）挂在**业务站**那个域上。它必须与 BASE 一致。
SID_DOMAIN = urlsplit(BASE).netloc
# 会话文件放哪。**从容器里取出来的那一份**（见 walk_sessions 的说明）：
# 宿主机 /tmp 里的同名文件可能是上一轮的，而拿着旧 sid 走查看起来
# 就像「登录坏了」。
# 默认是**服务器上那份持久的位置**（`/state/walks`，见 `walk_sessions`）拉到本地
# 之后的目录。别用服务器宿主机的 /tmp：那不是权威，而且它不报错。
SIDS = pathlib.Path(os.environ.get("WALK_DIR", "/tmp/walks"))

results: list[tuple[str, bool, str]] = []

# browser-use 把 helper（cdp / click_at_xy / goto_url …）注入到**被执行的脚本的
# globals 里**，而 import 进来的模块看不到自己那一层。所以由脚本显式交过来一次：
# `import walklib; walklib.bind(globals())`。
_H: dict = {}


# 输入框的定位**不能写死成一个 id**。上游同时有两个构建在发：一个把输入框渲染成
# `#prompt-textarea`，另一个是 ProseMirror 的 `[contenteditable="true"]`（还有一个
# 是登录页那种 `<textarea>`）。认 id 的后果是 2026-10-16 那一夜：页面明明是好的
# ——输入框就在那儿、还聚焦着、占位符写着「询问 ChatGPT」——而走查报「等不到输入框
# → 进不去」，接着把下面每一条都判成失败，还顺带把「模型没看见图」之类的现象都
# 记到了别的账上。
#
# **按能不能打字认，不按叫什么名字认。** 宽高要量：页面上不止一个 contenteditable
# （有的藏在弹层或模板里）。
COMPOSER = """(() => {
    const seen = document.querySelectorAll(
        '#prompt-textarea, [contenteditable="true"], textarea');
    for (const node of seen) {
        const box = node.getBoundingClientRect();
        if (box.width > 60 && box.height > 10) return node;
    }
    return null;
})()"""


# 「助手这一轮的回复」节点，同样是**取并集**：上游两个构建各挂各的钩子。
#   prod-a554（落地页那份）：**用户那一条**有 `[data-message-author-role="user"]`，
#                             而助手那一条**一个都没有**——它用 `[data-turn="assistant"]`
#   8779c9d7（应用那份）：  `[data-dil-message-id]`（回复由 DIL 渲染出来）
# 实测（2026-10-16，`prod-a55478c3` 上量，一次纯文字 + 一次生图）：
#   authorRole("assistant") 0、dilMessage 0、`[data-turn]` 恰好两条 =
#   [["user", …], ["assistant", "好"]]，而带图那一发是 `data-turn="assistant"` 里 3 张 img。
# 只认 authorRole 的后果是「这条消息发不出去」之类的结论全是假的——截图里回复就摆在
# 那儿，还带着复制/朗读/重试那一排按钮；而生图那一发更冤：图都画出来 1536x1024 了，
# 走查还在报「没有发出去」。
REPLY_SELECTORS = ('[data-message-author-role="assistant"]',
                   '[data-dil-message-id]',
                   '[data-turn="assistant"]')
REPLY = ", ".join(REPLY_SELECTORS)
# 「回复里的图」。**每个选择器都要各自接上 ` img`**：逗号列表里 `…, … img` 的
# `img` 只作用到最后一段，所以原来那句数的是「所有助手节点 + dil 里的图」——
# 一个把两件事加在一起的数，而它从来没被看出来，因为两半里总有一半是 0。
REPLY_IMG = ", ".join(f"{sel} img" for sel in REPLY_SELECTORS)


def replies() -> int:
    """页面上有几条助手回复。**数这个，不数某一个 id。**"""
    return int(value(f"document.querySelectorAll({json.dumps(REPLY)}).length") or 0)


def composer_found() -> bool:
    """输入框在不在（按上面那把尺子）。"""
    return bool(value(f"!!({COMPOSER})"))


def composer_text() -> str:
    """输入框里的字，顺手把它聚焦——后面打字都是打进聚焦的那个元素。"""
    got = value(f"""(() => {{
        const node = {COMPOSER};
        if (!node) return '';
        node.focus();
        return node.innerText || node.value || '';
    }})()""")
    return str(got or "")


def bind(scope: dict) -> None:
    """把 harness 注入的那几个 helper 拿进来。缺一个就当场报出来。"""
    for helper in ("cdp", "click_at_xy", "activate_tab", "current_tab", "goto_url",
                   "wait_for_load", "list_tabs", "switch_tab", "new_tab", "drain_events"):
        if helper not in scope:
            raise RuntimeError("调用方没有 " + helper + "——这个脚本不是 browser-use 跑起来的？")
        _H[helper] = scope[helper]


def own_tab() -> str:
    """**用我们自己的标签**，不碰用户正在用的那些。

    daemon 连的是**用户自己的浏览器**（9222），里面开着他们的 Telegram、邮件、
    文档。两个后果，都是踩出来的：

      * `goto_url` 导航的是**当前**标签——如果那正好是用户的页面，就等于把他的
        页面翻掉了。所以每次导航前先切到我们自己的标签。
      * `Network.clearBrowserCookies` 清的是**整个浏览器**的 cookie，会把用户
        登着的站点一起清掉。所以这里只删/写我们那一个 cookie（`cs_sid`）。
    """
    for tab in _H["list_tabs"]():
        url = str(tab.get("url") or "")
        if url.startswith(BASE) or url.startswith(CHAT):
            _H["switch_tab"](tab["target_id"])
            return tab["target_id"]
    tab = _H["new_tab"](f"{BASE}/dashboard")
    target = tab["target_id"] if isinstance(tab, dict) else str(tab)
    _H["switch_tab"](target)
    return target


def close_others() -> int:
    """把**我们自己的**多余标签关掉，只留一个当工作台。

    这不是收拾房间：**每一个聊天页都是一个在后台轮询的 SPA**。上一轮走查留下的
    五个标签会一直请求上游，于是下一轮量到的「进入聊天 4.9 秒」「发送到首字
    1.5 秒」里混着它们的排队——更坏的是它会撞上游的软限流，而限流的症状
    看起来像「这个站很慢」。2026-10-15 实测：浏览器里积了 26 个（一整天
    调试留下的），清掉之后再量。

    只关 `next.` / `chat.` 的：用户的 Telegram、邮件、文档一个都不碰。
    """
    closed = 0
    for tab in _H["list_tabs"]():
        url = str(tab.get("url") or "")
        if url.startswith(BASE) or url.startswith(CHAT):
            try:
                _H["cdp"]("Target.closeTarget", targetId=tab["target_id"])
                closed += 1
            except Exception:                 # noqa: BLE001 —— 关不掉就算了
                pass
    if closed:
        time.sleep(0.5)
    return closed


def goto(path: str) -> None:
    """切回我们自己的标签，再去某个路径。"""
    own_tab()
    _H["goto_url"](BASE + path if path.startswith("/") else path)


def check(name: str, ok: bool, note: str = "") -> None:
    results.append((name, bool(ok), note))
    # `flush=True`：走查跑到一半抛异常时，没刷出来的行会一起丢掉，
    # 于是「前面几个人怎么样」就没有了——而那时候最需要的正是那几行。
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{note}]" if note else ""),
          flush=True)


def summary() -> int:
    bad = [name for name, ok, _ in results if not ok]
    print()
    print(f"{len(results) - len(bad)}/{len(results)} 通过")
    if bad:
        print("没过：", *bad, sep="\n  ")
    return 1 if bad else 0


def wait_for(expr: str, seconds: float = 30.0, step: float = 0.2) -> float | None:
    """等一个 JS 表达式变真，返回等了多久；超时返回 None。

    量「进到哪儿了 / 什么时候能打字」都用它——**等待的秒数本身就是要量的数**，
    所以它返回时间而不是布尔值。`value()` 里那层重试在这里同样有用：导航途中
    求值会抛 IPC 超时，而那是「还没到」，不是「坏了」。
    """
    started = time.monotonic()
    while time.monotonic() - started < seconds:
        try:
            if value(expr):
                return time.monotonic() - started
        except Exception:                     # noqa: BLE001 —— 只认「还没到」
            pass
        time.sleep(step)
    return None


def value(expr: str, await_promise: bool = False):
    """跑一段 JS 取回值。

    `await_promise` 对 `(async () => …)()` 那种表达式**必须给**：不给的话
    evaluate 拿到的是一个 Promise 对象、`value` 是空的，而症状是「接口返回
    空列表」——看着像隔离把数据藏起来了，其实是量错了地方。
    """
    # **导航途中求值会卡住**：点了「进入聊天」之后页面正在换，这时
    # `Runtime.evaluate` 会等渲染进程，等不到就抛 5 秒的 IPC 超时——而那看起来
    # 像「走查崩了」，其实只是「还没到」。这里重试几次，把这个瞬时状态吸收掉。
    for attempt in range(4):
        try:
            return _H["cdp"]("Runtime.evaluate", expression=expr, returnByValue=True,
                             awaitPromise=await_promise)["result"].get("value")
        except Exception as exc:                     # noqa: BLE001 —— 只认超时这一类
            if "timed out" not in str(exc) or attempt == 3:
                raise
            time.sleep(0.5)
    return None


def text() -> str:
    return value("document.body.innerText") or ""


def log_in_sid(sid: str) -> None:
    """用一份**现成的会话 id** 登录（走查脚本从环境变量拿到的那种）。

    和 `log_in` 只差「sid 从哪来」，所以 cookie 那一段只有这一处：一处改了
    另一处没改，两条路就会对同一件事给出不同的结论。
    """
    own_tab()
    # 只动我们这一个 cookie：清整个浏览器会把用户自己登着的站点一起清掉
    # （2026-10-15 实测到浏览器里开着他们的 Telegram）。
    _H["cdp"]("Network.deleteCookies", name="cs_sid", domain=SID_DOMAIN)
    _H["cdp"]("Network.setCacheDisabled", cacheDisabled=True)
    _H["cdp"]("Network.setCookie", name="cs_sid", value=sid,
              domain=SID_DOMAIN, path="/", secure=True, httpOnly=True)


def log_in(label: str) -> None:
    """用服务器上做好的会话进站。每次先清 cookie：上一个用户的 cookie 留着，
    下一段就在前一个人的身份下走。"""
    log_in_sid((SIDS / f"{label}.sid").read_text().strip())


def settle(seconds: float = 1.0) -> None:
    """等页面稳一下——**不等 `wait_for_load`**（见 `click_selector` 的注释）。"""
    time.sleep(seconds)


def click_selector(selector: str) -> bool:
    """按选择器点一个元素。滚动进视野 + 激活标签是必须的（后台标签点了不生效）。"""
    root = _H["cdp"]("DOM.getDocument")["root"]["nodeId"]
    node = _H["cdp"]("DOM.querySelector", nodeId=root, selector=selector)["nodeId"]
    if not node:
        return False
    _H["activate_tab"](_H["current_tab"]())
    _H["cdp"]("DOM.scrollIntoViewIfNeeded", nodeId=node)
    time.sleep(0.25)
    box = _H["cdp"]("DOM.getBoxModel", nodeId=node)["model"]["content"]
    _H["click_at_xy"]((box[0] + box[2]) / 2, (box[1] + box[5]) / 2)
    # **点完之后不等 `wait_for_load`。** 它等的是 `document.readyState == complete`，
    # 而聊天页是一直在加载的 SPA——等它等不到就抛，而抛出来的是「走查崩了」这种
    # 看起来像页面坏了的结论。点完之后该等的是**我要的那个东西出现**（下面
    # `enter_chat` 里那张输入框），那才是有意义的等待。
    time.sleep(0.4)
    return True


def click_by_text(needle: str, limit: int = 400) -> bool:
    """按**可见文字**点一个按钮或链接（先打一个临时标记，再走 `click_selector`）。

    为什么要绕这一圈：可访问性树里的名字和 DOM 里的 innerText 不是一回事
    （图标、换行、省略号都可能差一点），而按坐标点又是必须的——**后台标签
    点了不生效，视野外的元素点了没反应**。所以先用 JS 找到那个元素、给它打上
    `data-walk-hit`，再让 `click_selector` 去做「滚进视野 + 激活标签 + 点中心」。
    """
    found = value(f"""(() => {{
        const needle = {json.dumps(needle)};
        const els = [...document.querySelectorAll('button, a, [role=button]')]
            .filter(e => (e.innerText || '').trim().includes(needle));
        if (!els.length) return 'none';
        els.forEach(e => e.removeAttribute('data-walk-hit'));
        els[0].setAttribute('data-walk-hit', '1');
        return 'ok';
    }})()""")
    if found != "ok":
        return False
    return click_selector("[data-walk-hit=\"1\"]")


_ERRHOOK = False

# 在每个**新文档**里先跑一遍的钩子。为什么不能用普通的 `value()` 注入：进聊天是
# 一次真正的导航，注入到旧文档里的钩子跟着旧文档一起没了，而报错正发生在新的
# 那一份里。`Page.addScriptToEvaluateOnNewDocument` 是 CDP 为这件事准备的。
_ERRHOOK_SRC = """(() => {
    if (window.__errs_hooked) return;
    window.__errs_hooked = true;
    window.__errs = [];
    addEventListener('error', e => window.__errs.push('error: ' + (e.message || e.type)));
    addEventListener('unhandledrejection', e =>
        window.__errs.push('reject: ' + String(e.reason).slice(0, 140)));
    const oldError = console.error;
    console.error = function (...a) {
        window.__errs.push('console: ' + String(a[0]).slice(0, 140));
        return oldError.apply(console, a);
    };
})();"""


def watch_errors() -> None:
    """把「页面自己报的错」记下来，供超时时打印。整个会话装一次就够。"""
    global _ERRHOOK
    if _ERRHOOK:
        return
    try:
        _H["cdp"]("Page.addScriptToEvaluateOnNewDocument", source=_ERRHOOK_SRC)
        _ERRHOOK = True
    except Exception as exc:                          # noqa: BLE001
        print(f"   （装不上报错钩子：{str(exc)[:60]}）", flush=True)


def enter_chat(seconds: float = 90.0) -> float:
    # 90 秒不是因为慢：**冷启动的浏览器**（全新 profile、没有任何缓存）第一次
    # 进聊天要把整个 SPA 拉下来，实测能到几十秒。之前 40 秒够用是因为那个
    # 浏览器是热的。
    """从概览点「进入聊天」，返回「点下去到能打字」的秒数；进不去返回 -1。

    先在可访问性树里确认按钮真的在，再按选择器取坐标去点：只按选择器点，等于
    承认「我按哪个元素」没被检查过；只按可访问性节点点，会遇到取不出坐标的节点。
    """
    goto("/dashboard")
    settle(1.2)
    watch_errors()
    names = [n.get("name", {}).get("value") or ""
             for n in _H["cdp"]("Accessibility.getFullAXTree")["nodes"]
             if n.get("role", {}).get("value") == "button"]
    if not any("进入聊天" in name for name in names):
        print("   （概览上没有「进入聊天」按钮 —— 网址 " + str(value("location.pathname")) + "）",
              flush=True)
        return -1.0
    started = time.time()
    if not click_selector('form[action="/chat/enter"] button'):
        return -1.0
    deadline = started + seconds
    while time.time() < deadline:
        if composer_found():
            return time.time() - started
        time.sleep(0.5)
    # 超时不能只说「没有输入框」：文档没到、到了但不是登录态、登录态而脚本没
    # 跑起来，这三件事的修法完全不同，而它们在这句话里长得一模一样。
    # 2026-10-16：连续两次在**部署重启之后的第一轮**遇到，中间每一轮都正常，
    # 而当时手上只有「进不去」三个字。
    print("   （等到超时还没有输入框；网址 " + str(value("location.href"))[:60] + "）",
          flush=True)
    print("   " + str(value("""JSON.stringify({
        ready: document.readyState,
        composer: [...document.querySelectorAll('#prompt-textarea, [contenteditable="true"], textarea')]
            .some(n => { const b = n.getBoundingClientRect();
                         return b.width > 60 && b.height > 10; }),
        fileInputs: document.querySelectorAll('input[type=file]').length,
        root: (() => { const r = document.querySelector('#__next, #root, main');
                       return r ? r.children.length : -1; })(),
        visible: document.body ? document.body.innerText.replace(/\\s+/g, ' ').slice(0, 140) : '',
        errs: (window.__errs || []).slice(0, 4),
        failed: performance.getEntriesByType('resource')
            .filter(r => (r.responseStatus || 0) >= 400)
            .map(r => (r.responseStatus + ' ' + r.name.replace(location.origin, ''))
                      .slice(0, 70)).slice(0, 8)})"""))[:700], flush=True)
    return -1.0


def sidebar_items(tries: int = 3) -> list[dict]:
    """侧栏**那一份数据**（会话列表接口），不是 DOM。

    侧栏的写法换过（2026-10 的版本用按钮而不是链接），照 DOM 数 `<a href="/c/">`
    会得到「侧栏是空的」——**看着像隔离成功、其实是量错了地方**。而这个接口正是
    页面自己用的那一份，隔离层的日志（`hid 3 of 4 items`）量的也是它。

    **读失败要出声。** 原来接口返回非 200 时会返回 `{"error": status}`，而上面那句
    `or []` 把它变成空清单——于是「接口 500」和「这个人真的只有 0 条」在报告里长得
    一模一样。2026-10-15 就是这么把一次读失败记成了「侧栏是空的」：镜像日志里
    明明白白写着同一时刻 `hid 4 of 28 items`（它明明返回了 24 条）。所以这里：
    非 200 打出来、并重试；三次都不行才返回空清单，而且那一次也会留下痕迹。
    """
    last = ""
    for _attempt in range(max(1, tries)):
        got = value("""(async () => {
            const r = await fetch('/backend-api/conversations?offset=0&limit=28&order=updated'
                                  + '&is_archived=false&is_starred=false',
                                  {credentials: 'same-origin'});
            const text = await r.text();
            let items = null;
            try { items = (JSON.parse(text).items || []).map(i => ({id: i.id, title: i.title})); }
            catch (error) { items = null; }
            return JSON.stringify({status: r.status, items: items,
                                   head: items === null ? text.slice(0, 120) : ''});
        })()""", await_promise=True)
        try:
            data = json.loads(got or "{}")
        except ValueError:
            last = f"（读不回来：{str(got)[:60]}）"
            time.sleep(1.0)
            continue
        status = data.get("status")
        if status == 200 and data.get("items") is not None:
            return data["items"]
        last = f"（状态 {status} {data.get('head', '')}）"
        time.sleep(1.5)
    print(f"   !! 侧栏那份数据读了 {tries} 次都不行 {last}", flush=True)
    return []


def sidebar_after_send(before_id: str, seconds: float = 25.0) -> list[dict]:
    """等侧栏里出现**新的一条**（和发之前那条不一样），返回整份清单。

    发完立刻读侧栏会读到旧的那一份——上游的列表接口有几秒的延迟，而单次读
    会把它读成「侧栏是空的」，看起来像隔离把用户自己的会话也藏了。
    """
    deadline = time.time() + seconds
    items = sidebar_items()
    while time.time() < deadline:
        newest = str(items[0].get("id")) if items else ""
        if newest and newest != before_id:
            return items
        time.sleep(2.0)
        items = sidebar_items()
    return items


def reply_text() -> str:
    """最后一条助手消息的文字（没有就空串）。"""
    return str(value(f"""(() => {{
        const nodes = [...document.querySelectorAll({json.dumps(REPLY)})];
        return nodes.length ? (nodes[nodes.length - 1].innerText || '') : '';
    }})()""") or "")


def wait_for_reply(seconds: float = 60.0, least: int = 2) -> str:
    """等最后一条助手消息**真的有字**，返回它的文字。

    `send()` 返回的是「出现了一个新的助手节点」——那是一个**占位**，不是回答。
    拿它当「有回复」，读到的会是空字符串，而结论会写成「模型没看见这张图」
    或者「生图没有输出」。2026-10-15 就是这么误判过一次。
    """
    wait_for(f"""(() => {{ const n = [...document.querySelectorAll({json.dumps(REPLY)})];
        return n.length > 0 && (n[n.length - 1].innerText || '')
            .trim().length >= {int(least)}; }})()""", seconds)
    # **等到它不再长**再读。只等「有字」会读到模型刚开口那一句：实测（2026-10-16）
    # 上传那一轮读到的是「正在分析 幅图片」——那是中间那句话，不是回答，于是
    # 「模型看见的是红色」被判成失败，而模型其实已经在看那张图了。
    settled, last = 0.0, ""
    deadline = time.time() + seconds
    while time.time() < deadline and settled < 1.6:
        now = reply_text().strip()
        if now and now == last:
            settled += 0.4
        else:
            settled = 0.0
            last = now
        time.sleep(0.4)
    return last


def clear_composer() -> None:
    """把输入框里的残字清掉（有才清，没有就不动）。"""
    box = composer_text()
    if box.strip():
        # 全选再按删除；直接改 innerText 是不生效的（那是个 contenteditable）。
        _H["cdp"]("Input.dispatchKeyEvent", type="keyDown", key="a",
                  code="KeyA", modifiers=4, windowsVirtualKeyCode=65)
        _H["cdp"]("Input.dispatchKeyEvent", type="keyUp", key="a",
                  code="KeyA", modifiers=4, windowsVirtualKeyCode=65)
        _H["cdp"]("Input.dispatchKeyEvent", type="keyDown", key="Backspace",
                  code="Backspace", windowsVirtualKeyCode=8)
        _H["cdp"]("Input.dispatchKeyEvent", type="keyUp", key="Backspace",
                  code="Backspace", windowsVirtualKeyCode=8)
        time.sleep(0.2)


# 「从电脑上传」那一项在不同构建里的名字。读**可访问性树**：DOM 的 innerText
# 在这几项上是空的（图标点击区），按文字找永远找不到。
UPLOAD_ITEMS = ("从电脑上传", "添加照片和文件", "Upload from computer", "Add photos and files")


def png_fixture(path: str, size: int = 8,
                rgb: tuple[int, int, int] = (220, 20, 20)) -> bytes:
    """当场拼一张**真的**纯色 PNG 写到 `path`，并把它返回。

    ## 为什么这件事必须由一个函数负责

    它坏过两次，两次都是**静静地**坏：

      1. 第一版是一串手写的十六进制，IDAT 的 adler32 根本对不上。
      2. 第二版按规范拼了块和 CRC，但扫描线写错——IHDR 声明 RGBA（每像素
         4 字节），扫描线却按 5 字节一行拼，于是 8 行解出 40 字节而不是 264。
         `file` 命令照样报它是 PNG，因为签名和 IHDR 都对。

    两次的后果是同一个：上传照旧成功（上游只当字节收下），所以「上传没有报错」
    一直是过的，而上游的解码器回 `image_parse_error`——**底下那条断言
    「模型看见的是红色」从来不可能成立**，因为模型看到的那张图不是这块红。
    2026-10-16 在生产上用真附件走出来，才把它和「产品坏了」区分开。

    所以这里做两件事：按规范拼（每行 `\\x00` + RGBA×size），以及**当场自查**
    （见 `verify_png`）。自查放在动手之前，坏数据就不会再走到上游去
    ——「我们这一侧通过」和「上游那一侧通过」是两个不同的断言。
    """
    import struct
    import zlib

    def chunk(kind: bytes, body: bytes) -> bytes:
        return (struct.pack(">I", len(body)) + kind + body
                + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF))

    pixel = bytes(rgb) + b"\xff"                 # r、g、b、不透明
    raw = (b"\x00" + pixel * size) * size        # 每行：1 字节滤波 + RGBA×size
    data = (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))
    verify_png(data, size)
    with open(path, "wb") as handle:
        handle.write(data)
    return data


def verify_png(data: bytes, size: int) -> None:
    """把 `data` 当成**别人给的**再解一遍：扫块、校 CRC、解 IDAT。

    自查不复用拼装那段代码——用同一套错假设验自己，只会一致地错。所以这里
    从字节流重新解析，只取 IDAT，再比长度。任何一步不对就抛，不返回布尔值：
    这是「动手之前拦住」，不是一条可以忽略的判定。
    """
    import binascii
    import struct
    import zlib

    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise SystemExit("拼出来的不是 PNG：签名不对")
    pos, idat, kinds = 8, b"", []
    while pos < len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        kind = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + length]
        crc = struct.unpack(">I", data[pos + 8 + length:pos + 12 + length])[0]
        if crc != (binascii.crc32(kind + body) & 0xFFFFFFFF):
            raise SystemExit(f"拼出来的 PNG 块 {kind!r} 的 CRC 不对")
        kinds.append(kind)
        if kind == b"IDAT":
            idat += body
        pos += 12 + length
    if kinds != [b"IHDR", b"IDAT", b"IEND"]:
        raise SystemExit(f"拼出来的 PNG 块序不对：{kinds}")
    want = size * (1 + 4 * size)
    got = len(zlib.decompress(idat))
    if got != want:
        raise SystemExit(f"拼出来的 PNG 解不开：{got} 字节，应当是 {want}")


def attach(path: str, tries: int = 4) -> bool:
    """把文件**按真实路径**挂上去：点「＋」→ 点「从电脑上传」→ 喂给选文件框。

    为什么要这么绕：客户端的上传**不是**从 `input[type=file]` 的 change 开始的，
    而是从菜单那一项的处理器开始的。直接往 input 塞文件（`DOM.setFileInputFiles`）
    会让缩略图出现、消息也发得出去——因为客户端确实收到了文件——但**上传的编排
    从来没被触发**：实测服务侧一次 `POST /backend-api/files` 都没有，模型回
    「未见图片」。2026-10-16 之前一整轮走查都卡在这里，而它看起来像产品坏了。

    几个必须照做的细节：
      * 附件按钮要给时间：同一坐标点四次、两次才开出菜单，所以这里重试；
      * 菜单项只在**可访问性树**里读得到名字；
      * 先 `Page.setInterceptFileChooserDialog` 拦下系统选文件框，再从
        `Page.fileChooserOpened` 事件里取那个 `backendNodeId`——`DOM.setFileInputFiles`
        **必须带一个节点 id**，不给会报 "Either nodeId, backendNodeId or objectId
        must be specified"。
    """
    _H["cdp"]("Page.enable")
    _H["cdp"]("Page.setInterceptFileChooserDialog", enabled=True)
    for _ in range(max(1, tries)):
        _H["drain_events"]()
        root = _H["cdp"]("DOM.getDocument")["root"]["nodeId"]
        found = _H["cdp"]("DOM.querySelector", nodeId=root,
                          selector='button[aria-label*="添加文件"], '
                                   'button[aria-label*="Add files"]')
        if not found.get("nodeId"):
            time.sleep(1.0)
            continue
        box = _H["cdp"]("DOM.getBoxModel", nodeId=found["nodeId"])["model"]["content"]
        _H["activate_tab"](_H["current_tab"]())
        time.sleep(0.4)
        _H["click_at_xy"]((box[0] + box[2]) / 2, (box[1] + box[5]) / 2)
        time.sleep(1.5)
        items = [n for n in _H["cdp"]("Accessibility.getFullAXTree")["nodes"]
                 if (n.get("name", {}).get("value") or "").strip() in UPLOAD_ITEMS
                 and n.get("backendDOMNodeId")]
        if not items:
            continue
        item = _H["cdp"]("DOM.getBoxModel",
                         backendNodeId=items[0]["backendDOMNodeId"])["model"]["content"]
        _H["click_at_xy"]((item[0] + item[2]) / 2, (item[1] + item[5]) / 2)
        time.sleep(1.5)
        opened = [e for e in _H["drain_events"]()
                  if "fileChooser" in str(e.get("method", ""))]
        if not opened:
            continue
        _H["cdp"]("DOM.setFileInputFiles", files=[path],
                  backendNodeId=opened[0]["params"]["backendNodeId"])
        return True
    return False


def send(prompt: str, seconds: float = 90.0) -> float:
    """打字、回车，等到助手的第一条消息出现。返回秒数；等不到返回 -1。

    **发之前先清空输入框。** 上一次没发出去的残字留在里面时，`Input.insertText`
    会把它和新内容拼成**一条**消息（插入点在前），于是两个人看到的是
    两句话粘在一起，而走查报告的是「发得出去」——2026-10-15 上传那一条就是
    这么变成两个提示词一句话的，现象则是「模型没看见这张图」。
    """
    if not composer_found():
        return -1.0
    clear_composer()
    # **打完字要回头看一眼它进去了没有。** 2026-10-16 实测过一次：输入框的节点
    # 已经在了（`composer_found()` 为真、高度也够），但页面的脚本还没把事件接上，
    # 于是 `Input.insertText` 打进去的字**没进输入框**；回车什么都没发出去，
    # 而 `send()` 只能报「等不到回复」——看起来像那辆车发不出消息。
    # 所以：打完确认一次，没进去就再打一次（最多三次）。三个字以内的重试不会
    # 造成重复发送：内容没进输入框时，回车本来也不会发出任何东西。
    for _try in range(3):
        _H["cdp"]("Input.insertText", text=prompt)
        time.sleep(0.6)
        if prompt.split()[0].lower() in composer_text().lower():
            break
    before = replies()
    started = time.time()
    _H["cdp"]("Input.dispatchKeyEvent", type="keyDown", key="Enter", code="Enter",
        windowsVirtualKeyCode=13, nativeVirtualKeyCode=13)
    _H["cdp"]("Input.dispatchKeyEvent", type="keyUp", key="Enter", code="Enter",
        windowsVirtualKeyCode=13, nativeVirtualKeyCode=13)
    # **回车不一定生效。** 实测（2026-10-16）有一轮文字留在输入框里没发出去
    # （`replies` 还是 0、输入框里还是那句话），而发送键是活的。所以这里留一条：
    # 几秒之内没有新的回复节点，就点那个键——真实用户也是这么发的。
    time.sleep(3.0)
    if replies() <= int(before):
        root = _H["cdp"]("DOM.getDocument")["root"]["nodeId"]
        got = _H["cdp"]("DOM.querySelector", nodeId=root,
                        selector='button[aria-label*="发送"], '
                                 'button[data-testid*="send"], '
                                 'button[aria-label*="Send"]')
        if got.get("nodeId"):
            box = _H["cdp"]("DOM.getBoxModel", nodeId=got["nodeId"])["model"]["content"]
            _H["activate_tab"](_H["current_tab"]())
            _H["click_at_xy"]((box[0] + box[2]) / 2, (box[1] + box[5]) / 2)
    deadline = started + seconds
    while time.time() < deadline:
        if replies() > before:
            return time.time() - started
        time.sleep(0.3)
    return -1.0


def conversation_id() -> str:
    path = str(value("location.pathname") or "")
    return path.split("/c/")[1] if "/c/" in path else ""
