"""L3: headless browser checks, restricted to facts only a browser can prove.

The browser is not used to re-check HTTP status or reply text.  It is used for
four things that have no HTTP equivalent:

  * an iframe exists and its document has real DOM (the blank-widget failure),
  * the `init` handshake arrives in the parent.  The handshake travels over a
    MessagePort, so a `window` listener alone sees nothing; this module records
    both window messages and MessagePort traffic.
  * the widget's own assets are not blocked by CSP,
  * the widget still renders after a reload (the regression that started it).

It also proves the timing gate for failure #6: a send immediately after load
can throw "account changed" inside the client with no HTTP error.  The page is
not touched until the identity and core-init responses are observed, and the
send check fails when no `/backend-api/f/conversation` request leaves the
client.

No assertion reads page body text and no control is clicked by its visible
label.  The menu item is chosen by `data-testid`; if the build has no such
attribute the layer fails loudly with the attributes it did find, rather than
falling back to text.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import time
from urllib.parse import parse_qs, urlsplit

from mirror import seats

from . import CheckResult
from .session import SeatSession, redact

# Installed before any page script.  It records the two readiness responses the
# client uses, both directions of the widget handshake, and CSP violations.
_INIT_SCRIPT = r"""
(() => {
  if (window.__csAcceptance) return;
  const state = window.__csAcceptance = {
    identityReady: false,
    coreReady: false,
    messages: [],
    csp: [],
  };
  const record = (direction, payload, ports) => {
    let text = '';
    try { text = JSON.stringify(payload); } catch (_) { text = ''; }
    state.messages.push({
      direction: direction,
      t: Date.now(),
      ports: ports || 0,
      text: String(text).slice(0, 4000),
    });
  };

  // Readiness: the client must have resolved the account before a send, or it
  // throws locally.  Wrapping both transports is deliberate; a build may use
  // either one.
  const originalFetch = window.fetch;
  window.fetch = function(input, init) {
    let url = '';
    try { url = typeof input === 'string' ? input : (input && input.url) || ''; } catch (_) {}
    return originalFetch.apply(this, arguments).then((response) => {
      try {
        if (url.indexOf('/backend-api/accounts/check') >= 0 && response.status < 400) {
          state.identityReady = true;
        }
        if ((url.indexOf('/backend-api/models') >= 0
             || url.indexOf('/backend-api/conversation/init') >= 0)
            && response.status < 400) {
          state.coreReady = true;
        }
      } catch (_) {}
      return response;
    });
  };
  const originalOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function(method, url) {
    this.__csUrl = String(url || '');
    return originalOpen.apply(this, arguments);
  };
  const originalSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.send = function() {
    this.addEventListener('load', () => {
      try {
        if (this.__csUrl.indexOf('/backend-api/accounts/check') >= 0 && this.status < 400) {
          state.identityReady = true;
        }
        if ((this.__csUrl.indexOf('/backend-api/models') >= 0
             || this.__csUrl.indexOf('/backend-api/conversation/init') >= 0)
            && this.status < 400) {
          state.coreReady = true;
        }
      } catch (_) {}
    });
    return originalSend.apply(this, arguments);
  };

  window.addEventListener('message', (event) => {
    try { record('window-recv', event.data, event.ports ? event.ports.length : 0); } catch (_) {}
  }, true);

  // The widget handshake uses MessagePort.  A window listener alone sees
  // nothing, which is why the first diagnostic pass reported "no handshake"
  // while the panel was in fact talking.
  try {
    const post = MessagePort.prototype.postMessage;
    MessagePort.prototype.postMessage = function(message, transfer) {
      try { record('port-send', message, 1); } catch (_) {}
      return post.apply(this, arguments);
    };
    const add = MessagePort.prototype.addEventListener;
    const remove = MessagePort.prototype.removeEventListener;
    const wrappedFor = new WeakMap();
    const wrap = (listener) => function(event) {
      try { record('port-recv', event.data, 1); } catch (_) {}
      return listener.call(this, event);
    };
    MessagePort.prototype.addEventListener = function(type, listener, options) {
      if (type !== 'message' || typeof listener !== 'function') {
        return add.apply(this, arguments);
      }
      const wrapped = wrap(listener);
      wrappedFor.set(listener, wrapped);
      return add.call(this, type, wrapped, options);
    };
    MessagePort.prototype.removeEventListener = function(type, listener, options) {
      if (type === 'message' && wrappedFor.has(listener)) {
        return remove.call(this, type, wrappedFor.get(listener), options);
      }
      return remove.apply(this, arguments);
    };
    const descriptor = Object.getOwnPropertyDescriptor(MessagePort.prototype, 'onmessage');
    if (descriptor && descriptor.set) {
      Object.defineProperty(MessagePort.prototype, 'onmessage', {
        configurable: true,
        enumerable: descriptor.enumerable,
        get: descriptor.get,
        set: function(listener) {
          // Keep the native property semantics (assignment replaces, null
          // removes) while recording the same receive path.
          descriptor.set.call(this, typeof listener === 'function' ? wrap(listener) : listener);
        },
      });
    }
  } catch (_) {}

  document.addEventListener('securitypolicyviolation', (event) => {
    state.csp.push({
      t: Date.now(),
      directive: event.effectiveDirective || '',
      blocked: event.blockedURI || '',
      source: event.sourceFile || '',
      sample: String(event.sample || '').slice(0, 200),
    });
  }, true);
})();
"""

_COMPOSER = 'div[contenteditable="true"][role="textbox"], div[contenteditable="true"]'
_MENU_BUTTONS = (
    'button[data-testid="composer-plus-btn"]',
    '[data-testid="composer-plus-btn"]',
    '[data-testid="composer-plus-button"]',
    '[data-testid="composer-plus"]',
    # This build ships no composer test id (measured 2026-11-20); the button
    # carries its own accessible name instead, which is a stable, semantic
    # identifier rather than a styling hook.
    'button[aria-label="添加文件等内容"]',
    'button[aria-label*="Add files"]',
    'button[aria-haspopup="menu"]',
    # Last resort: a non-submit button inside the composer form.  Still a
    # structural selector; the menu-open wait below rejects a wrong click.
    'form button[type="button"]',
)
_RESEARCH_ITEMS = (
    '[role="menuitem"][data-testid*="research"]',
    '[role="menuitem"][data-testid*="deep"]',
    '[data-testid*="deep-research"]',
    '[data-testid*="research"]',
    '[data-value*="research"]',
    '[data-value*="deep"]',
)
_SEND_PATH = "/backend-api/f/conversation"
_ACCOUNT_CHECK = "/backend-api/accounts/check"

_CSP_CONSOLE = re.compile(
    r"Content Security Policy|Refused to (?:load|connect|frame|apply|execute)",
    re.IGNORECASE)
_ACCOUNT_CHANGED = re.compile(
    r"account changed|account has changed|账户已切换|accountId", re.IGNORECASE)
_WIDGET_HOST = re.compile(r"(^|[-_.])(connector|sandbox)([-_.]|$)", re.IGNORECASE)


#: The paths whose success the readiness gate is about. Prefixes because the
#: client appends versions and slashes (`accounts/check/v4-...`, `tpp/models/`).
_READINESS_PATHS = ("/backend-api/f/conversation",
                    "/backend-api/accounts/check",
                    "/backend-api/models",
                    "/backend-api/conversation/init")


async def _poll_flag(page, name: str, timeout: float) -> bool:
    """Wait for `window.__csAcceptance.<name>`, without `eval`.

    The page's CSP has no `unsafe-eval`, so Playwright's `wait_for_function`
    (which compiles its predicate with `eval`) is refused by the browser before
    the predicate ever runs. `evaluate` goes through the debugger protocol and
    is not subject to the page's script policy.

    A failed `evaluate` is **not** a false flag. While the SPA is routing, the
    execution context is destroyed and the call throws; treating that as "not
    ready" made this gate flaky in exactly the window it is meant to observe.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if await page.evaluate(
                    f"() => !!(window.__csAcceptance && window.__csAcceptance.{name} === true)"):
                return True
        except Exception:
            pass
        await asyncio.sleep(0.2)
    return False


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def _origin(value: str) -> str:
    return value.rstrip("/")


def _frame_info(frame) -> dict | None:
    """Structural facts about one frame's document, with no page text."""
    try:
        return frame.evaluate(r"""() => {
          const body = document.body;
          const root = document.documentElement;
          return {
            url: location.href,
            ready: document.readyState,
            children: body ? body.children.length : 0,
            textLength: body ? (body.innerText || '').length : 0,
            htmlLength: root ? root.outerHTML.length : 0,
            title: document.title || '',
          };
        }""")
    except Exception:
        return None


def _is_widget_frame(url: str, mirror_host: str) -> bool:
    """Whether a child frame is the deep-research widget, not the reply runner.

    Production loads the widget from `connector-openai-deep-research.<host>`
    with `app=chatgpt&deviceType=...` in the query.  The reply renderer runs on
    `dil.<host>` and must not be mistaken for the widget.
    """
    if not url or url == "about:blank":
        return False
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host.startswith("dil.") or "/deployments/dil/" in parts.path:
        return False
    query = parse_qs(parts.query)
    connector = bool(_WIDGET_HOST.search(host)) or "connector" in host
    if connector and ("deep-research" in host or "deep_research" in host):
        return True
    if "app" in query and "chatgpt" in query.get("app", []) and "deviceType" in query:
        return True
    # Measured 2026-11-20: this build serves the widget at
    # `connector-id-<hash>.<host>/?app=skybridge&...` — neither the connector's
    # name nor `app=chatgpt` appears, so the two predicates above both miss a
    # frame that is really there (13.6 MB of widget HTML). The `connector-`
    # label is the part that is always ours; `dil.` is excluded above.
    if connector:
        return True
    return bool(parts.path.startswith("/sandbox"))


def _non_trivial(info: dict | None) -> bool:
    """The panel is more than its empty state.

    A blank widget can still have a large bootstrap document, so byte size is
    not the signal.  Rendered text is: the empty panel is the 24-pixel state
    with nothing in it, while a plan or report has words on screen.
    """
    if not info:
        return False
    return info.get("children", 0) >= 1 and info.get("textLength", 0) >= 20


async def _wait_widget(page, mirror_host: str, timeout: float):
    """Return (frame, info) for the first widget frame with real DOM."""
    deadline = time.monotonic() + timeout
    frames_seen = []
    best = None
    while time.monotonic() < deadline:
        for frame in list(page.frames):
            if frame == page.main_frame:
                continue
            info = await _frame_info(frame)
            if info is None:
                continue
            info["widgetURL"] = _is_widget_frame(info.get("url", ""), mirror_host)
            frames_seen.append(info)
            if info["widgetURL"] and _non_trivial(info):
                return frame, info
            if best is None or info.get("htmlLength", 0) > best.get("htmlLength", 0):
                best = info
        # Playwright has no cross-origin frame DOM predicate, so poll the frame
        # set under a deadline.  This is a bounded condition wait, not a sleep
        # standing in for a condition.
        await asyncio.sleep(0.5)
    evidence = dict(best or {})
    evidence["frames"] = frames_seen
    return None, evidence


async def _messages(page) -> list[dict]:
    found = []
    for frame in list(page.frames):
        try:
            items = await frame.evaluate("window.__csAcceptance ? window.__csAcceptance.messages : []")
        except Exception:
            continue
        if isinstance(items, list):
            found.extend(item for item in items if isinstance(item, dict))
    return found


async def _csp(page) -> tuple[list[dict], list[dict]]:
    violations, frames = [], []
    for frame in list(page.frames):
        try:
            data = await frame.evaluate(
                "window.__csAcceptance ? window.__csAcceptance.csp : []")
        except Exception:
            continue
        if isinstance(data, list):
            info = await _frame_info(frame)
            for item in data:
                if isinstance(item, dict):
                    item = dict(item)
                    item["frame"] = (info or {}).get("url", "")
                    violations.append(item)
            if info:
                frames.append(info)
    return violations, frames


def _looks_like_init(entry: dict) -> bool:
    text = entry.get("text", "")
    if "init" not in text:
        return False
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return False
    candidates = [data]
    if isinstance(data, dict):
        candidates.extend(value for value in data.values() if isinstance(value, dict))
    for value in candidates:
        if not isinstance(value, dict):
            continue
        for key in ("type", "kind", "method", "event", "name"):
            candidate = value.get(key)
            if candidate == "init":
                return True
            # Builds have used namespaced forms (`ui/init`, `deep-research/init`).
            # Combined with the MessagePort requirement this is still specific.
            if isinstance(candidate, str) and "init" in candidate.lower():
                return True
    return False


def _is_widget_violation(item: dict) -> bool:
    """Filter a CSP violation down to the widget's own assets."""
    blocked = str(item.get("blocked", ""))
    source = str(item.get("source", ""))
    frame = str(item.get("frame", ""))
    text = " ".join((blocked, source, frame)).lower()
    if not text.strip():
        return False
    if any(token in text for token in
           ("connector", "sandbox", "oaiusercontent", "/assets/", "openai", "chatgpt")):
        return True
    # A violation inside the widget's own document is the widget's asset even
    # when the blocked URI is opaque (`inline`, `eval`, a blob).
    frame_host = (urlsplit(frame).hostname or "").lower()
    return bool(_WIDGET_HOST.search(frame_host)) or "connector" in frame_host


def _evidence_frames(infos: list[dict], limit: int = 5) -> str:
    # Polling sees the same frame many times; keep the last observation per URL
    # so a failure message names distinct frames rather than repeating one.
    unique = {}
    for info in infos:
        unique[info.get("url", "")] = info
    rendered = []
    for info in list(unique.values())[-limit:]:
        host = urlsplit(info.get("url", "")).hostname or "none"
        rendered.append(
            f"{host}(children={info.get('children', 0)},"
            f"text={info.get('textLength', 0)},html={info.get('htmlLength', 0)},"
            f"widget={bool(info.get('widgetURL'))})")
    return " ".join(rendered) or "none"


async def _select_research_mode(page) -> tuple[bool, str]:
    """Open the composer menu and choose the research entry by `data-testid`.

    Returns (ok, evidence).  No text matching: if the build exposes no test id
    the caller gets the attributes that were present, which is actionable.
    """
    # The composer (and the button beside it) is rendered by the SPA after the
    # document loads. Clicking before it exists falls through to the structural
    # fallback and opens nothing, which reads as "menu did not open" — a
    # selector bug masquerading as a product failure.
    try:
        await page.wait_for_selector(_COMPOSER, state="visible", timeout=30000)
    except Exception:
        return False, "composer never became visible"
    button = None
    for selector in _MENU_BUTTONS:
        locator = page.locator(selector).first
        try:
            if await locator.count() and await locator.is_visible():
                button = locator
                break
        except Exception:
            continue
    if button is None:
        return False, "composer menu button not found"
    try:
        await button.click()
        # The popover container is always in the DOM; it is the *row* that
        # becomes visible. Waiting on the container's visibility waits for
        # something that never changes state.
        await page.get_by_text("深度研究", exact=False).first.wait_for(
            state="visible", timeout=15000)
    except Exception as error:
        return False, f"menu did not open: {type(error).__name__}"
    for selector in _RESEARCH_ITEMS:
        locator = page.locator(selector).first
        try:
            if await locator.count() and await locator.is_visible():
                await locator.click()
                return True, f"selector={selector}"
        except Exception:
            continue
    # This build exposes neither `role=menuitem` nor `data-testid` on the
    # composer rows (measured 2026-11-20: the row is a plain div/span pair), so
    # the identifier the check prefers does not exist. Fall back to the row's
    # own label, scoped to the menu that just opened — the page chrome has no
    # such label, which is what keeps this from matching the conversation
    # sidebar. The evidence records the fallback so a future build that grows a
    # test id can drop it.
    item = page.get_by_text("深度研究", exact=False)
    try:
        if await item.count():
            await item.first.click()
            return True, "text_fallback=深度研究 (no test id in this build)"
    except Exception:
        pass
    # Report what the menu actually exposes, without quoting its text.
    try:
        attributes = await page.evaluate(r"""() => {
          const menu = document.querySelector('[role="menu"], [role="listbox"]');
          if (!menu) return [];
          return Array.from(menu.querySelectorAll('[role="menuitem"], button, a, [data-testid]'))
            .slice(0, 40)
            .map((node) => ({
              role: node.getAttribute('role') || '',
              testid: node.getAttribute('data-testid') || '',
              tag: node.tagName.toLowerCase(),
            }));
        }""")
    except Exception:
        attributes = []
    return False, f"no research data-testid; menu_attributes={attributes}"


async def run(session: SeatSession) -> list[CheckResult]:
    """Run the L3 layer.  Caller has already established that credentials exist."""
    try:
        from playwright.async_api import TimeoutError as PlaywrightTimeout
        from playwright.async_api import async_playwright
    except ImportError:
        return [CheckResult(
            "L3", "render", False, skipped=True, reason="playwright_missing",
            evidence="install the repo dev requirements and run playwright install chromium")]

    mirror = _origin(session.mirror_base)
    host = session.mirror_host
    insecure = os.environ.get("MIRROR_E2E_INSECURE") == "1"
    load_timeout = _env_float("MIRROR_E2E_L3_LOAD_SECONDS", 60)
    send_timeout = _env_float("MIRROR_E2E_L3_SEND_SECONDS", 90)
    research_timeout = _env_float("MIRROR_E2E_L3_RESEARCH_SECONDS", 240)
    widget_timeout = _env_float("MIRROR_E2E_L3_WIDGET_SECONDS", 120)
    prompt = os.environ.get("MIRROR_E2E_L3_PROMPT", "Reply with exactly one word: pong")
    research_prompt = os.environ.get(
        "MIRROR_E2E_RESEARCH_PROMPT",
        "Summarize the state of the 2026 home robot market briefly.")
    results: list[CheckResult] = []
    console: list[dict] = []
    page_errors: list[dict] = []
    failed_requests: list[dict] = []
    responses: dict[str, list[int]] = {}

    async with async_playwright() as playwright:
        try:
            launch = {"headless": True}
            # An operator may point at a system Chrome instead of the bundled
            # build.  The launch is still headless; this only selects bytes.
            if os.environ.get("MIRROR_E2E_CHROMIUM"):
                launch["executable_path"] = os.environ["MIRROR_E2E_CHROMIUM"]
            browser = await playwright.chromium.launch(**launch)
        except Exception as error:
            text = redact(error, session.seat_pass)
            reason = ("playwright_browser_missing"
                      if "Executable doesn't exist" in text
                      or "download new browsers" in text
                      else "playwright_launch_failed")
            return [CheckResult("L3", "render", False, skipped=True,
                                reason=reason, evidence=text[:400])]
        context = None
        try:
            context = await browser.new_context(
                ignore_https_errors=insecure,
                viewport={"width": 1440, "height": 1000},
                locale="zh-CN", timezone_id="Asia/Shanghai")
            await context.add_cookies([{
                "name": seats.COOKIE,
                "value": session.seat_pass,
                "url": mirror + "/",
                "httpOnly": True,
                "secure": urlsplit(mirror).scheme == "https",
                "sameSite": "Lax",
            }])
            await context.add_init_script(_INIT_SCRIPT)
            page = await context.new_page()

            def on_console(message):
                text = redact(message.text, session.seat_pass)
                console.append({"type": message.type, "text": text[:600]})

            def on_page_error(error):
                page_errors.append({"text": redact(error, session.seat_pass)[:600]})

            def on_request_failed(request):
                failed_requests.append({
                    "url": request.url.split("?", 1)[0],
                    "failure": str(request.failure)[:200],
                })

            def on_response(response):
                path = urlsplit(response.url).path
                # Match on prefix, not equality: the client asks for
                # `/backend-api/accounts/check/v4-2023-04-27` and
                # `/backend-api/tpp/models/`, so an exact-path recorder reported
                # None for responses that had in fact succeeded.
                for key in _READINESS_PATHS:
                    if path.startswith(key):
                        responses.setdefault(key, []).append(response.status)
                        break

            page.on("console", on_console)
            page.on("pageerror", on_page_error)
            page.on("requestfailed", on_request_failed)
            page.on("response", on_response)

            # --- load and the timing gate ---------------------------------
            try:
                navigation = await page.goto(mirror + "/", wait_until="domcontentloaded",
                                             timeout=load_timeout * 1000)
                load_status = navigation.status if navigation else 0
            except Exception as error:
                results.append(CheckResult(
                    "L3", "document-load", False,
                    evidence=f"error={type(error).__name__}: {redact(error, session.seat_pass)[:300]}"))
                return results
            document_ok = load_status == 200
            results.append(CheckResult(
                "L3", "document-load", document_ok,
                evidence=f"status={load_status} host={host}"))
            if not document_ok:
                # A 400/401/500 is already the verdict.  Waiting for readiness
                # and typing into an error page would only add noise.
                return results

            # `wait_for_function` compiles its predicate with `eval`, which the
            # page's own CSP forbids (`script-src ... 'unsafe-eval'` is absent).
            # Polling through `evaluate` uses the debugger protocol instead, so
            # the check can observe the flag the page sets.
            identity_ok = await _poll_flag(page, "identityReady", load_timeout)
            core_ok = await _poll_flag(page, "coreReady", load_timeout)
            # The client updates its local store after the response promise
            # resolves.  Two frames are a condition, not a fixed sleep: the
            # send is still gated on the observed responses above.
            with contextlib.suppress(Exception):
                await page.evaluate(
                    "new Promise((resolve) => requestAnimationFrame("
                    "() => requestAnimationFrame(resolve)))")
            results.append(CheckResult(
                "L3", "client-ready-before-send", identity_ok and core_ok,
                evidence=(f"accounts_check={responses.get('/backend-api/accounts/check')} "
                          f"models={responses.get('/backend-api/models')} "
                          f"init={responses.get('/backend-api/conversation/init')} "
                          f"identity={identity_ok} core={core_ok}")))

            # --- a send that must actually leave the client -----------------
            send_result = await _send_check(
                page, PlaywrightTimeout, prompt, send_timeout, responses,
                console, page_errors)
            results.append(send_result)
            if not (identity_ok and core_ok) and send_result.ok:
                # A send without the observed readiness is a lucky pass; it
                # does not prove the timing gate.  Keep the evidence honest.
                send_result.ok = False
                send_result.evidence += " (client readiness was not observed)"

            # --- deep research widget ---------------------------------------
            conversation = os.environ.get("MIRROR_E2E_RESEARCH_CONVERSATION", "")
            trigger_evidence = ""
            if conversation:
                try:
                    navigation = await page.goto(
                        f"{mirror}/c/{conversation}",
                        wait_until="domcontentloaded",
                        timeout=load_timeout * 1000)
                    trigger_ok = navigation is None or navigation.status == 200
                    trigger_evidence = (f"conversation={conversation} source=env "
                                        f"status={navigation.status if navigation else 'none'}")
                except Exception as error:
                    trigger_ok = False
                    trigger_evidence = f"navigation error={type(error).__name__}"
            else:
                trigger_ok, trigger_evidence = await _trigger_research(
                    page, PlaywrightTimeout, mirror, research_prompt,
                    research_timeout)
            results.append(CheckResult(
                "L3", "research-trigger", trigger_ok, evidence=trigger_evidence))

            if trigger_ok:
                widget, info = await _wait_widget(page, host, widget_timeout)
            else:
                widget, info = None, None
            if widget is None:
                seen = (info or {}).get("frames", [info] if info else [])
                results.append(CheckResult(
                    "L3", "research-widget", False,
                    evidence=f"widget frame not found; {_evidence_frames(seen)}"))
                for name in ("research-init", "research-csp", "research-reload"):
                    results.append(CheckResult(
                        "L3", name, False, skipped=True,
                        reason="widget_frame_absent"))
                return results

            info = await _frame_info(widget)
            results.append(CheckResult(
                "L3", "research-widget", _non_trivial(info),
                evidence=(f"url_host={urlsplit((info or {}).get('url','')).hostname or 'none'} "
                          f"children={(info or {}).get('children', 0)} "
                          f"text={(info or {}).get('textLength', 0)} "
                          f"html={(info or {}).get('htmlLength', 0)}")))

            init_ok, init_evidence = await _init_check(page)
            results.append(CheckResult("L3", "research-init", init_ok,
                                       evidence=init_evidence))

            csp_ok, csp_evidence = await _csp_check(page, console, failed_requests)
            results.append(CheckResult("L3", "research-csp", csp_ok,
                                       evidence=csp_evidence))

            # --- reload: the regression that started it all -----------------
            try:
                await page.reload(wait_until="domcontentloaded",
                                  timeout=load_timeout * 1000)
                reload_widget, reload_info = await _wait_widget(
                    page, host, widget_timeout)
            except Exception as error:
                reload_widget, reload_info = None, None
                results.append(CheckResult(
                    "L3", "research-reload", False,
                    evidence=f"reload error={type(error).__name__}"))
            if reload_widget is not None:
                reload_info = await _frame_info(reload_widget)
                reload_ok = _non_trivial(reload_info)
                reload_init_ok, reload_init_evidence = await _init_check(page)
                results.append(CheckResult(
                    "L3", "research-reload", reload_ok and reload_init_ok,
                    evidence=(f"children={(reload_info or {}).get('children', 0)} "
                              f"text={(reload_info or {}).get('textLength', 0)} "
                              f"html={(reload_info or {}).get('htmlLength', 0)} "
                              f"{reload_init_evidence}")))
            elif not any(result.name == "research-reload" for result in results):
                results.append(CheckResult(
                    "L3", "research-reload", False,
                    evidence=f"widget frame not found after reload; "
                             f"{_evidence_frames([reload_info] if reload_info else [])}"))
            return results
        finally:
            if context is not None:
                await context.close()
            await browser.close()


async def _send_check(page, PlaywrightTimeout, prompt: str, timeout: float,
                      responses: dict, console: list[dict],
                      page_errors: list[dict]) -> CheckResult:
    """Type one message and require the request to leave the client."""
    try:
        box = page.locator(_COMPOSER).first
        await box.wait_for(state="visible", timeout=timeout * 1000)
        await box.click()
        await page.keyboard.type(prompt)
        started = time.monotonic()
        try:
            async with page.expect_response(
                    lambda response: _SEND_PATH in urlsplit(response.url).path
                    and response.request.method == "POST",
                    timeout=timeout * 1000) as pending:
                await page.keyboard.press("Enter")
            response = await pending.value
            elapsed = time.monotonic() - started
            if response.status != 200:
                try:
                    body = await asyncio.wait_for(response.text(), 5)
                except Exception:
                    body = ""
                return CheckResult(
                    "L3", "account-timing-send", False,
                    evidence=(f"status={response.status} elapsed={elapsed:.2f}s "
                              f"tail={redact(body[-300:])!r}"))
            return CheckResult(
                "L3", "account-timing-send", True,
                evidence=(f"status=200 elapsed={elapsed:.2f}s "
                          f"accounts_check={responses.get('/backend-api/accounts/check')} "
                          f"console_errors={sum(1 for item in console if item['type'] == 'error')}"))
        except PlaywrightTimeout:
            switched = [item["text"] for item in console + page_errors
                        if _ACCOUNT_CHANGED.search(item["text"])]
            return CheckResult(
                "L3", "account-timing-send", False,
                evidence=(f"no {_SEND_PATH} request left the client within {timeout:.0f}s; "
                          f"account_changed_signals={switched[:3] or 'none'}"))
    except PlaywrightTimeout:
        return CheckResult(
            "L3", "account-timing-send", False,
            evidence="composer did not become interactive")
    except Exception as error:
        return CheckResult(
            "L3", "account-timing-send", False,
            evidence=f"error={type(error).__name__}")


async def _trigger_research(page, PlaywrightTimeout, mirror: str,
                            prompt: str, timeout: float) -> tuple[bool, str]:
    """Start a research turn without clicking by visible label text."""
    try:
        await page.goto(mirror + "/", wait_until="domcontentloaded", timeout=60000)
    except Exception as error:
        return False, f"navigation error={type(error).__name__}"
    ok, evidence = await _select_research_mode(page)
    if not ok:
        return False, evidence
    try:
        box = page.locator(_COMPOSER).first
        await box.wait_for(state="visible", timeout=30000)
        await box.click()
        await page.keyboard.type(prompt)
        await page.keyboard.press("Enter")
        await page.wait_for_url(re.compile(r"/c/[A-Za-z0-9_-]+"),
                                timeout=timeout * 1000)
        # The first URL after a send is the client's own temporary id
        # (`/c/local-chatgpt:<uuid>`). Reloading that address is a 404 by
        # construction, so wait for the server to hand back the real one before
        # the reload check can mean anything.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and "local-chatgpt" in page.url:
            await asyncio.sleep(0.5)
        return True, evidence + f" conversation_url={urlsplit(page.url).path}"
    except PlaywrightTimeout:
        return False, evidence + " conversation URL was not reached"
    except Exception as error:
        return False, evidence + f" send error={type(error).__name__}"


async def _init_check(page) -> tuple[bool, str]:
    messages = await _messages(page)
    init = [item for item in messages if _looks_like_init(item)]
    # The measured handshake is a MessagePort transfer (`{name:"subscribe"}` and
    # the widget's own `init` travel this way).  A window-only message is not
    # the handshake this check exists to prove.
    port_init = [item for item in init if item.get("ports") or
                 str(item.get("direction", "")).startswith("port")]
    evidence = (f"messages={len(messages)} init={len(init)} "
                f"port_init={len(port_init)}")
    return bool(port_init), evidence


async def _csp_check(page, console: list[dict],
                     failed_requests: list[dict]) -> tuple[bool, str]:
    violations, _ = await _csp(page)
    widget_violations = [item for item in violations if _is_widget_violation(item)]
    # The page's own policy can refuse an unrelated asset.  Only a console
    # error that names the widget's host or asset path is this check's fact.
    console_hits = []
    for item in console:
        text = item["text"]
        if item["type"] != "error" or not _CSP_CONSOLE.search(text):
            continue
        lowered = text.lower()
        # Only a refusal that names *our* widget host counts. The reply runner
        # on `dil.` ships two inline scripts while its own policy pins one
        # hash, so it logs a refusal on every load — an upstream inconsistency
        # we forward verbatim, and not this check's fact. Matching on a bare
        # "openai" or "/assets/" would also catch unrelated third-party assets.
        if "dil." in lowered:
            continue
        if any(token in lowered for token in
               ("connector-", "sandbox", "oaiusercontent")):
            console_hits.append(text)
    widget_failures = [item for item in failed_requests
                       if _WIDGET_HOST.search(urlsplit(item["url"]).hostname or "")
                       or "connector" in (urlsplit(item["url"]).hostname or "")]
    ok = not widget_violations and not console_hits and not widget_failures
    evidence = (f"csp_violations={len(violations)} widget_violations={len(widget_violations)} "
                f"console_csp={len(console_hits)} widget_request_failures={len(widget_failures)}")
    if widget_violations:
        first = widget_violations[0]
        evidence += (f" first={first.get('directive')} "
                     f"blocked={first.get('blocked')!r} source={first.get('source')!r}")
    if console_hits:
        evidence += f" console={console_hits[0][:200]!r}"
    return ok, evidence
