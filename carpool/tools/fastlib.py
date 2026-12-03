"""快档 E2E 的共用层：缓存、事件等待、轨迹、席位锁、服务端断言。

设计口径见 `docs/E2E.md`。和 `walklib.py` 的分工：

  * `walklib` 是**严格档**的地基：冷缓存、逐步断言、每步都读 DOM。
  * 这里只提供快档需要的东西：持久缓存、事件等待、不中断的轨迹记录。
    页面的选择器/发送动作**直接复用 walklib**，不抄第二份——两处会漂。

browser-use 把 helper 注入到被执行脚本的 globals 里，所以调用方要
`import fastlib; fastlib.bind(globals())`（和 walklib 的约定一样）。

## 轨迹不是日志

每一步都写一行 `{name, t_ms, ok, url}`，但**不做断言**：快档只在起点和终点
断言，中间偏了由失败后的轨迹回答「偏在哪一步」。失败时额外落
`failure.png`、`console.txt`、`failed_requests.txt`，只保留最近 20 次。
"""
from __future__ import annotations

import base64
import contextlib
import fcntl
import json
import os
import pathlib
import re
import shutil
import time
from urllib.parse import urlsplit

BASE = (os.environ.get("E2E_BASE") or "https://chatshare.tv").rstrip("/")
CHAT = (os.environ.get("E2E_CHAT") or "https://chat.chatshare.tv").rstrip("/")
SID_DOMAIN = urlsplit(BASE).netloc
ARTIFACTS = pathlib.Path(os.environ.get("E2E_ARTIFACTS") or "/tmp/e2e-runs")
KEEP_RUNS = 20

# 席位锁的目录：/run 在 Linux 上合适，macOS 没有；退回 /tmp。
LOCK_DIR = pathlib.Path(os.environ.get("E2E_LOCK_DIR")
                        or ("/run/e2e-locks" if os.path.isdir("/run") else "/tmp/e2e-locks"))

_H: dict = {}
_started = False
_turn_proof = None

_ERRHOOK = """(() => {
    if (window.__e2e_hooked) return;
    window.__e2e_hooked = true;
    window.__e2e_errs = [];
    addEventListener('error', e => window.__e2e_errs.push('error: ' + (e.message || e.type)));
    addEventListener('unhandledrejection', e =>
        window.__e2e_errs.push('reject: ' + String(e.reason).slice(0, 160)));
    const oldError = console.error;
    console.error = function (...a) {
        window.__e2e_errs.push('console: ' + String(a[0]).slice(0, 160));
        return oldError.apply(console, a);
    };
})();"""


def bind(scope: dict) -> None:
    for helper in ("cdp", "click_at_xy", "activate_tab", "current_tab", "goto_url",
                   "list_tabs", "switch_tab", "new_tab", "wait_for_load", "drain_events"):
        if helper not in scope:
            raise RuntimeError("调用方没有 " + helper + " —— 这不是 browser-use 跑起来的？")
        _H[helper] = scope[helper]
    # `wait_reply` 要用 walklib 选回复节点；不在这里一起绑，调用方少一句
    # `walklib.bind(globals())` 就会在等待中途炸 KeyError('cdp')（实测）。
    import walklib
    walklib.bind(scope)


# ---------------------------------------------------------------- 基础


def value(expr: str, await_promise: bool = False):
    """求值，吸收「导航途中」的 IPC 超时（那是还没到，不是坏了）。"""
    for attempt in range(3):
        try:
            return _H["cdp"]("Runtime.evaluate", expression=expr, returnByValue=True,
                             awaitPromise=await_promise)["result"].get("value")
        except Exception as exc:                       # noqa: BLE001
            if "timed out" not in str(exc) or attempt == 2:
                raise
            time.sleep(0.3)
    return None


def wait_until(expr: str, seconds: float = 30.0, step: float = 0.1) -> float | None:
    """等一个 JS 表达式变真，返回等了多久；超时 None。**不要用固定 sleep 代替它。**"""
    started = time.monotonic()
    while time.monotonic() - started < seconds:
        try:
            if value(expr):
                return time.monotonic() - started
        except Exception:                              # noqa: BLE001
            pass
        time.sleep(step)
    return None


def own_tab() -> str:
    """用我们自己的标签，不翻用户正在看的页面。"""
    for tab in _H["list_tabs"]():
        url = str(tab.get("url") or "")
        if url.startswith(BASE) or url.startswith(CHAT):
            _H["switch_tab"](tab["target_id"])
            return tab["target_id"]
    tab = _H["new_tab"](f"{BASE}/")
    target = tab["target_id"] if isinstance(tab, dict) else str(tab)
    _H["switch_tab"](target)
    return target


def prepare_network() -> None:
    own_tab()
    _H["cdp"]("Network.enable")
    _H["cdp"]("Network.setCacheDisabled", cacheDisabled=False)


def use_session(sid: str) -> None:
    """带上登录会话：**只动 cs_sid 这一个 cookie**，不碰用户的其他登录态。

    快档不清 cookie、不清缓存（那是严格档的事）：缓存正是提速的来源。
    """
    prepare_network()
    _H["cdp"]("Network.deleteCookies", name="cs_sid", domain=SID_DOMAIN)
    _H["cdp"]("Network.setCookie", name="cs_sid", value=sid, domain=SID_DOMAIN,
              path="/", secure=True, httpOnly=True)


def drop_session() -> None:
    prepare_network()
    _H["cdp"]("Network.deleteCookies", name="cs_sid", domain=SID_DOMAIN)


def open_page(path: str, fresh: bool = True, wait_body: float = 20.0) -> str:
    """去一个页面。`fresh` 给 URL 加一个一次性参数，让**文档**走新请求；
    静态资源仍然走缓存（它们的名字里带内容哈希）。"""
    own_tab()
    url = BASE + path if path.startswith("/") else path
    if fresh:
        url += ("&" if "?" in url else "?") + f"__e2e={int(time.time() * 1000)}"
    _H["goto_url"](url)
    # SPA 的 readyState 会一直 complete 又变化；等 body 有内容即可。
    wait_until("document.body && document.body.innerText.length > 0", wait_body, 0.1)
    return str(value("location.href") or url)


def submit_form(selector: str) -> bool:
    """提交一个表单（requestSubmit 会触发 submit 事件与校验）。"""
    return bool(value(f"""(() => {{
        const f = document.querySelector({json.dumps(selector)});
        if (!f) return 0;
        f.requestSubmit();
        return 1;
    }})()"""))


def click_js(selector: str) -> bool:
    return bool(value(f"""(() => {{
        const el = document.querySelector({json.dumps(selector)});
        if (!el) return 0;
        el.click();
        return 1;
    }})()"""))


def path() -> str:
    return str(value("location.pathname") or "")


def page_text() -> str:
    return str(value("document.body ? document.body.innerText : ''") or "")


def anonymous_page() -> bool:
    """聊天页是否是「没登录」的那一版。

    账号软限流时上游会把**匿名页面**发给镜像，但 `/backend-api/*` 仍然 200
    （`health.classify` 里那一类）。这一版页面依赖 `/unauth-mweb/*` 资源，
    发消息必失败——不在发之前认出来，就会白等 60 秒再报「没有回复」。
    """
    return bool(value('!!(document.body && document.body.innerText.includes("免费注册"))'))


def challenge_page() -> bool:
    """Cloudflare 的「请验证您是真人」插页。

    它在**入站边缘**就可能出现（头像、验证框、没有 SPA），和账号状态无关；
    等输入框只会等到 90 秒超时，而报告里看不出是挑战。跳板模式绕开入站 CF，
    所以这条只在 `--browser local` 上会命中。
    """
    # Cloudflare 的中文插页标题是「请稍候…」，正文是
    # "Enable JavaScript and cookies to continue"（2026-10-18 实测：上游
    # 挑战页正是这一版，旧判据一个都不认，于是白等 90 秒再报「没有输入框」）。
    return bool(value("""!!(document.body && (
        document.body.innerText.includes("请验证您是真人")
        || document.body.innerText.includes("Verify you are human")
        || document.body.innerText.includes("Enable JavaScript and cookies to continue")
        || document.title.includes("请稍候")
        || document.title.includes("Just a moment")))"""))


# **只认真正的输入框。** 新 UI 在脚本水合前会先渲染一个 `name="prompt-textarea"`
# 的 <textarea>，它在原生 <form> 里：往里打字再回车 = GET 提交，文字会跑进
# URL（实测 `/?prompt-textarea=Reply+with...`），页面重载，什么也没发出去。
# 水合完成后那个元素变成 contenteditable 的 ProseMirror，事件才归应用管。
_COMPOSER_REAL = """(() => {
    const ok = el => el && (el.isContentEditable || el.getAttribute('contenteditable') === 'true')
        && el.getBoundingClientRect().width > 60 && el.getBoundingClientRect().height > 10;
    const main = document.querySelector('#prompt-textarea');
    if (ok(main)) return main;
    return [...document.querySelectorAll('[contenteditable="true"]')].find(ok) || null;
})()"""


def composer_real() -> bool:
    return bool(value(f"!!({_COMPOSER_REAL})"))


def composer_expr() -> str:
    """给 `wait_until` 用的表达式（它只收 JS 字符串）。"""
    return f"!!({_COMPOSER_REAL})"


def _focus_real() -> bool:
    return bool(value(f"""(() => {{
        const node = {_COMPOSER_REAL};
        if (!node) return 0;
        node.focus();
        return 1;
    }})()"""))


def _composer_text() -> str:
    return str(value("""(() => {
        const n = document.querySelector('#prompt-textarea');
        return n ? (n.innerText || n.value || '') : '';
    })()""") or "")


def wait_path(prefix: str, seconds: float = 30.0) -> float | None:
    return wait_until(f"location.pathname.startsWith({json.dumps(prefix)})", seconds)


def wait_text(needle: str, seconds: float = 30.0) -> float | None:
    return wait_until(
        f"!!(document.body && document.body.innerText.includes({json.dumps(needle)}))",
        seconds)


def press_enter() -> None:
    for kind in ("keyDown", "keyUp"):
        _H["cdp"]("Input.dispatchKeyEvent", type=kind, key="Enter", code="Enter",
                  windowsVirtualKeyCode=13, nativeVirtualKeyCode=13)


def account_status() -> int:
    """同源问一次 `/backend-api/me`：200 = 座位票据生效。

    比看 DOM 强：页面上的登录按钮在 SPA 水合前后出现的时机不一样，而这一发
    是服务端给的答案。镜像重启会让已签发的票据失效（`seats._LOCAL_KEY` 是
    进程级的），这时这里回 401/403，而页面看起来只是「还没登录」。
    """
    got = value("""(async () => {
        try {
            const r = await fetch('/backend-api/me', {credentials: 'same-origin'});
            return r.status;
        } catch (error) { return 0; }
    })()""", await_promise=True)
    return int(got or 0)


def send_prompt(prompt: str, seconds: float = 60.0) -> float:
    """打字、回车、等助手节点出现。返回秒数；发不出去返回 -1。

    和 `walklib.send` 的区别有两处，都是新 UI 上踩出来的：

      * **只往 contenteditable 里打**。水合前的兜底 <textarea> 在原生 form 里，
        回车会把文字提交进 URL。见 `_COMPOSER_REAL`。
      * **不在回车后固定睡 3 秒**。改成「1.5 秒还没出现回复节点、且输入框里
        还有字」才点发送键——判据从时间变成状态，正常路径不付那 3 秒。
    """
    import walklib

    if not composer_real():
        return -1.0
    _focus_real()
    if _composer_text().strip():
        # 全选再删；直接改 innerText 对 contenteditable 不生效。
        for kind in ("keyDown", "keyUp"):
            _H["cdp"]("Input.dispatchKeyEvent", type=kind, key="a", code="KeyA",
                      modifiers=4, windowsVirtualKeyCode=65)
        for kind in ("keyDown", "keyUp"):
            _H["cdp"]("Input.dispatchKeyEvent", type=kind, key="Backspace",
                      code="Backspace", windowsVirtualKeyCode=8)
        time.sleep(0.15)
    for _try in range(3):
        _H["cdp"]("Input.insertText", text=prompt)
        time.sleep(0.25)
        if prompt.split()[0].lower() in _composer_text().lower():
            break
    global _turn_proof
    from verify_chat_turns import NetworkProof
    if "drain_events" not in _H:
        raise RuntimeError("chat stream evidence unavailable")
    _H["drain_events"]()
    _turn_proof = NetworkProof(_H["cdp"], _H["drain_events"])
    before = walklib.replies()
    watch = FailureWatch()
    beat = Heartbeat("已发送，等助手节点")
    started = time.monotonic()
    press_enter()
    clicked = False
    while time.monotonic() - started < seconds:
        beat.tick()
        signal = watch.check()
        if signal:
            raise RuntimeError("发送中止：" + signal)
        if walklib.replies() > before:
            signal = watch.check()
            if signal:
                raise RuntimeError("发送中止：" + signal)
            return time.monotonic() - started
        if not clicked and time.monotonic() - started > 1.5:
            clicked = True
            still_there = prompt.split()[0].lower() in _composer_text().lower()
            if still_there:                    # 回车没生效，换成点发送键
                try:
                    walklib.click_selector('button[aria-label*="发送"], '
                                           'button[data-testid*="send"], '
                                           'button[aria-label*="Send"]')
                except Exception:              # noqa: BLE001
                    pass
        time.sleep(0.2)
    return -1.0


# ---------------------------------------------------------------- 报错钩子


def watch_errors() -> None:
    """装一次；**每个新文档**都会带上（进聊天是整页导航）。"""
    try:
        _H["cdp"]("Page.addScriptToEvaluateOnNewDocument", source=_ERRHOOK)
    except Exception:                                  # noqa: BLE001
        pass


def console_errors() -> list[str]:
    got = value("JSON.stringify(window.__e2e_errs || [])")
    try:
        return json.loads(got or "[]")[:20]
    except ValueError:
        return []


# 已知噪声：健康页面上也会出现，不能当失败信号（否则每条 journey 都被打断）。
_CONSOLE_NOISE = (
    "Datadog Browser SDK",
    "Minified React error #418",      # hydration mismatch，页面仍可用
    "MISSING_TRANSLATION",
    "RecoverableError",
)


def fatal_console_errors() -> list[str]:
    """控制台里**不是已知噪声**的错误。"""
    return [line for line in console_errors()
            if not any(noise in line for noise in _CONSOLE_NOISE)]


def failed_requests() -> list[str]:
    got = value("""JSON.stringify((performance.getEntriesByType('resource') || [])
        .filter(r => (r.responseStatus || 0) >= 400)
        .map(r => ((r.responseStatus || 0) + ' ' + String(r.name).replace(location.origin, '')))
        .slice(0, 20))""")
    try:
        return json.loads(got or "[]")
    except ValueError:
        return []


def conversation_failures() -> list[str]:
    """`/f/conversation` 这一族里**没有正常拿到响应**的请求。

    `failed_requests()` 只看 >=400，会漏掉被中断的流（responseStatus 为 0，
    浏览器报 ERR_HTTP2_PROTOCOL_ERROR / ERR_CONNECTION_CLOSED）。发送链路
    出问题时，正是这一族先有信号。
    """
    got = value("""JSON.stringify((performance.getEntriesByType('resource') || [])
        .filter(r => String(r.name).includes('/f/conversation'))
        .filter(r => (r.responseStatus || 0) >= 400
                  || ((r.responseStatus || 0) === 0 && r.duration > 0))
        .map(r => ((r.responseStatus || 0) + ' ' + String(r.name)
            .replace(location.origin, '')).slice(0, 140))
        .slice(-6))""")
    try:
        return json.loads(got or "[]")
    except ValueError:
        return []


_FAIL_MARKERS = (
    ("sw", "页面报 Something went wrong"),
    ("ff", "页面报 Failed to fetch"),
    ("seat", "会话不属于当前席位"),
    ("cf", "Cloudflare 挑战页"),
)

_FAIL_JS = """(() => {
    const t = document.body ? document.body.innerText : '';
    const n = s => t.split(s).length - 1;
    return JSON.stringify({
        sw: n('Something went wrong'),
        ff: n('Failed to fetch'),
        seat: n('此内容不属于当前席位'),
        cf: (document.title.includes('请稍候')
             || t.includes('Enable JavaScript and cookies to continue')) ? 1 : 0,
        errs: (window.__e2e_errs || []).slice(-5)
    });
})()"""


def marker_delta(before: dict, after: dict) -> str:
    """比较两次计数，返回第一条**新出现**的失败信号（没有就空串）。

    不能用「页面里有没有这句话」判断：上一次失败留下的错误气泡还在 DOM 里，
    会把下一轮一开始就误判成失败。只看**计数增加**。
    """
    for key, label in _FAIL_MARKERS:
        if int(after.get(key) or 0) > int(before.get(key) or 0):
            return label
    return ""


class Heartbeat:
    """每秒一行：正在等什么、已等多久。人盯着终端就能知道卡在哪。"""

    def __init__(self, label: str) -> None:
        self.label = label
        self.started = time.monotonic()
        self.next_at = 1

    def tick(self) -> None:
        elapsed = int(time.monotonic() - self.started)
        if elapsed >= self.next_at:
            print(f"  … {self.label} {elapsed}s", flush=True)
            self.next_at = elapsed + 1


class FailureWatch:
    """等待期间盯着失败信号；新信号出现就立刻中止，而不是等到超时。"""

    def __init__(self) -> None:
        self.before = self._counts()
        self.net_before = len(conversation_failures())
        self.err_before = len(fatal_console_errors())

    @staticmethod
    def _counts() -> dict:
        try:
            return json.loads(value(_FAIL_JS) or "{}")
        except (ValueError, TypeError):
            return {}

    def check(self) -> str:
        signal = marker_delta(self.before, self._counts())
        if signal:
            return signal
        net = conversation_failures()
        if len(net) > self.net_before:
            return "发送请求失败：" + net[-1]
        errs = fatal_console_errors()
        if len(errs) > self.err_before:
            return "控制台错误：" + errs[-1][:160]
        return ""


def turn_complete(proof, state):
    if proof is None or len(proof.sent) != 1:
        return False
    row = next(iter(proof.sent.values()))
    if row.get("transport_failed") or row.get("stream_error") or state.get("error"):
        raise RuntimeError("chat stream failed")
    return (row.get("status") == 200 and row.get("completed") is True
            and not state.get("stop", True) and bool(state.get("reply")))


def wait_reply(seconds: float = 60.0) -> str:
    """Require this turn's semantic stream completion AND generation UI end."""
    from verify_chat_turns import STATE
    watch = FailureWatch()
    beat = Heartbeat("等生成完成")
    deadline = time.monotonic() + seconds
    if _turn_proof is None:
        raise RuntimeError("no correlated send proof")
    while time.monotonic() < deadline:
        beat.tick()
        signal = watch.check()
        if signal:
            raise RuntimeError("等待回复中止：" + signal)
        _turn_proof.poll()
        state = value(STATE) or {}
        if turn_complete(_turn_proof, state):
            return str(state["reply"]).strip()
        time.sleep(0.4)
    raise TimeoutError("chat stream or generation UI did not complete")


def screenshot(path_like: pathlib.Path) -> None:
    try:
        data = _H["cdp"]("Page.captureScreenshot", format="png")["data"]
        path_like.write_bytes(base64.b64decode(data))
    except Exception:                                  # noqa: BLE001
        pass


# ---------------------------------------------------------------- 轨迹


class Trace:
    """一次运行 = 一个目录；失败时把能回答「偏在哪」的东西都落下。"""

    def __init__(self, scenario: str, seat: str) -> None:
        stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime())
        self.dir = ARTIFACTS / f"{stamp}-{scenario}-{seat}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.steps: list[dict] = []
        self.started = time.monotonic()
        self.scenario = scenario

    def step(self, name: str, ok: bool = True) -> None:
        try:
            where = path()[:200]
        except Exception:                              # noqa: BLE001
            where = ""
        self.steps.append({"name": name, "ok": bool(ok),
                           "t_ms": round((time.monotonic() - self.started) * 1000),
                           "url": where})
        print(f"  [{self.steps[-1]['t_ms']:>6}ms] {name}", flush=True)
        self._flush("running")

    def _flush(self, state: str) -> None:
        """每一步落一次盘。命令被外层超时杀掉时，进程没有机会写 fail()，
        没有这个文件就只剩「超时」两个字——而最后一步往往就是答案。"""
        payload = {"scenario": self.scenario, "state": state,
                   "elapsed_ms": round((time.monotonic() - self.started) * 1000),
                   "steps": self.steps}
        tmp = self.dir / "trace.json.tmp"
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            tmp.replace(self.dir / "trace.json")
        except OSError:
            pass

    def fail(self, error: BaseException | str) -> pathlib.Path:
        # 失败时页面可能正好在导航，取任何东西都可能再抛一次——收尸不能因为
        # 收尸失败而把真正的错误盖住。
        for name, getter in (("console.txt", console_errors),
                             ("failed_requests.txt", failed_requests)):
            try:
                (self.dir / name).write_text("\n".join(getter()) + "\n",
                                             encoding="utf-8")
            except Exception:                          # noqa: BLE001
                (self.dir / name).write_text("(unavailable)\n", encoding="utf-8")
        screenshot(self.dir / "failure.png")
        try:
            where = str(value("location.href") or "")
        except Exception:                              # noqa: BLE001
            where = ""
        payload = {
            "scenario": self.scenario,
            "ok": False,
            "error": str(error)[:500],
            "elapsed_ms": round((time.monotonic() - self.started) * 1000),
            "steps": self.steps,
            "url": where,
        }
        (self.dir / "trace.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return self.dir

    def done(self, ok: bool, note: str = "") -> dict:
        payload = {"scenario": self.scenario, "ok": bool(ok), "note": note[:300],
                   "elapsed_ms": round((time.monotonic() - self.started) * 1000),
                   "steps": self.steps, "dir": str(self.dir)}
        (self.dir / "trace.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        prune()
        return payload


def prune() -> None:
    runs = sorted(p for p in ARTIFACTS.glob("*") if p.is_dir())
    for old in runs[:-KEEP_RUNS]:
        shutil.rmtree(old, ignore_errors=True)


# ---------------------------------------------------------------- 席位锁


@contextlib.contextmanager
def seat_lock(seat: str):
    """同号同席位不许并发。拿不到锁就抛，让调用方换一个席位。

    并行只在不同席位之间安全：同一个席位同时跑两条，互相会踩输入框和限流。
    """
    LOCK_DIR.mkdir(parents=True, exist_ok=True)
    path = LOCK_DIR / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', seat)}.lock"
    handle = open(path, "w")                        # noqa: SIM115
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"席位 {seat} 正在被另一条 E2E 使用") from exc
        yield
    finally:
        with contextlib.suppress(Exception):
            fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def emit(payload: dict) -> None:
    """最后一行给编排器读；其余输出照常给人看。"""
    print("E2E_RESULT " + json.dumps(payload, ensure_ascii=False), flush=True)
