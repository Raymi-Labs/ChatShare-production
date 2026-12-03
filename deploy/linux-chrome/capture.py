"""Read active isolated Chrome context in memory; only fixed diagnostics leave it."""

import asyncio
import json
import os
import re
import sys
import time
from contextlib import contextmanager, suppress

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright

PHASES = frozenset(('capture.playwright_enter', 'capture.playwright_exit',
    'capture.connect_cdp', 'capture.load_dom', 'capture.identity', 'capture.cookies',
    'capture.exit_trace', 'runtime.lock_wait', 'runtime.open', 'runtime.capture',
    'runtime.cleanup', 'import.connect_cdp', 'import.cookies', 'import.page_ready', 'import.navigate'))
_diagnostic_stream = None
TARGET_PAGE_TIMEOUT = 10.0
ERROR_PAGE_DIAGNOSTIC_TIMEOUT = 1.0
ERROR_PAGE_CODES = frozenset((
    'ERR_PROXY_CONNECTION_FAILED', 'ERR_TUNNEL_CONNECTION_FAILED',
    'ERR_CONNECTION_RESET', 'ERR_NAME_NOT_RESOLVED', 'ERR_TIMED_OUT',
    'ERR_ABORTED', 'ERR_SOCKS_CONNECTION_FAILED', 'ERR_CONNECTION_REFUSED',
    'ERR_CONNECTION_CLOSED', 'ERR_INTERNET_DISCONNECTED', 'ERR_NETWORK_CHANGED',
    'ERR_CERT_AUTHORITY_INVALID', 'ERR_CERT_COMMON_NAME_INVALID',
    'ERR_CERT_DATE_INVALID', 'ERR_CERT_INVALID'))


def enable_safe_diagnostics():
    """Only our fixed JSON reaches original stderr; raw fd2/Python stderr is null.

    Called before config load/uvicorn. Saved fd is non-inheritable; children and
    third-party loggers cannot inherit it. Unit stdout remains null. Never enable
    journal stderr without this switch. No files containing credentials are read.
    """
    global _diagnostic_stream
    fd = os.dup(2)
    os.set_inheritable(fd, False)
    with open(os.devnull, 'w') as sink:
        os.dup2(sink.fileno(), 2)
    _diagnostic_stream = os.fdopen(fd, 'w', buffering=1)


@contextmanager
def phase(name, *, deadline=None):
    if name not in PHASES:
        raise ValueError('invalid_diagnostic_phase')
    start = time.monotonic()

    def emit(outcome, origin='none', elapsed=0):
        row = dict(event='capture_diagnostic', phase=name, elapsed_ms=elapsed,
                   outcome=outcome, timeout_origin=origin)
        # Observation must not replace the original exception or skip cleanup.
        with suppress(OSError):
            print(json.dumps(row, separators=(',', ':')),
                  file=_diagnostic_stream or sys.stderr, flush=True)

    emit('begin')
    outcome, origin = 'ok', 'none'
    try:
        yield
    except asyncio.CancelledError:
        outcome = 'cancelled'  # Not evidence of a caller/transport deadline.
        raise
    except (TimeoutError, PlaywrightTimeoutError):
        outcome = 'timeout'
        origin = ('runtime_capture_deadline' if deadline is not None and deadline.expired()
                  else 'operation_timeout')
        raise
    except BaseException:
        outcome = 'error'
        raise
    finally:
        emit(outcome, origin, max(0, int((time.monotonic() - start) * 1000)))


class ObservedPlaywright:
    """Delegate manager lifetime unchanged; never close the managed browser."""
    async def __aenter__(self):
        self.manager = async_playwright()
        with phase('capture.playwright_enter'):
            return await self.manager.__aenter__()

    async def __aexit__(self, *exc):
        with phase('capture.playwright_exit'):
            return await self.manager.__aexit__(*exc)


def guard_diagnostic(guard, reason, contexts, pages=None, present=False):
    """Fixed cardinality classes only; never page URLs or exception strings."""
    if ((guard, reason) not in (('context_count', 'ok'),
            ('context_count', 'profile_isolation_failed'),
            ('page_selection', 'ok'), ('page_selection', 'chatgpt_page_missing'))
            or type(contexts) is not int or contexts < 0
            or pages is not None and (type(pages) is not int or pages < 0)
            or type(present) is not bool):
        raise ValueError('invalid_diagnostic_guard')
    def count(value):
        return 'zero' if value == 0 else 'one' if value == 1 else 'multiple'
    row = dict(event='capture_guard', guard=guard,
               result='ok' if reason == 'ok' else 'reject', reason=reason,
               context_count=count(contexts),
               page_count='unknown' if pages is None else count(pages),
               chatgpt_page_present=present)
    try:
        print(json.dumps(row, separators=(',', ':')),
              file=_diagnostic_stream or sys.stderr, flush=True)
    except OSError:
        pass  # Observation must not replace the original guard/cleanup behavior.


def exportable_cookies(cookies):
    # A plain HTTP jar cannot represent CHIPS partition scope. Leave these in
    # Chrome and omit them from export; never strip their partition metadata.
    # Required session/device cookies must remain representable or fail closed.
    result = []
    for cookie in cookies:
        partitioned = any(k in cookie for k in ('partitionKey', 'partitionKeyOpaque', 'partitioned', 'partition_key'))
        if partitioned:
            if cookie['name'].startswith('__Secure-next-auth.session-token') or cookie['name'] == 'oai-did':
                raise ValueError('partitioned_identity_cookie')
            continue
        result.append(cookie)
    return result


async def error_page_diagnostic(page):
    """Read only a browser-owned error-code node, never an auth/application body.

    The JS rechecks the location after DOM readiness to avoid reading an app
    document if a navigation has occurred. No network, retry or navigation.
    Known inspection failures leave the original page-selection rejection intact.
    """
    url = page.url
    browser_error = url == 'chrome-error://chromewebdata/'
    neterror = url == 'about:neterror' or url.startswith('about:neterror?')
    path = url.split('?', 1)[0].split('#', 1)[0]
    subtype = ('chrome_error' if browser_error else 'neterror' if neterror
               else 'official_auth_error' if path in (
                   'https://chatgpt.com/auth/error', 'https://chatgpt.com/auth/error/')
               else 'not_error_page')
    code = 'UNAVAILABLE'
    if browser_error or neterror:
        try:
            async with asyncio.timeout(ERROR_PAGE_DIAGNOSTIC_TIMEOUT):
                await page.wait_for_load_state('domcontentloaded', timeout=1000)
                raw = await page.evaluate("""() => {
                    const u = location.href;
                    if (u !== 'chrome-error://chromewebdata/' &&
                        u !== 'about:neterror' && !u.startsWith('about:neterror?')) return null;
                    return document.querySelector('.error-code')?.textContent ?? null;
                }""")
            if isinstance(raw, str):
                raw = raw.strip()
                code = (raw if raw in ERROR_PAGE_CODES else 'ERR_CERT_OTHER'
                        if re.fullmatch(r'ERR_CERT_[A-Z_]+', raw) else 'OTHER')
        except (TimeoutError, PlaywrightError):
            pass  # Diagnostic-only deadline/failure; original rejection follows.
    row = dict(event='capture_error_page', subtype=subtype, error_code=code)
    with suppress(OSError):
        print(json.dumps(row, separators=(',', ':')),
              file=_diagnostic_stream or sys.stderr, flush=True)


async def wait_for_target_page(browser, context):
    """Observe first URL commit only; never navigate or repair an existing page.

    Only an empty context or an uncommitted blank page may wait. CDP version
    readiness is not page readiness. Browser has no public context-created
    event, so the bounded event wait also checks context identity every 100ms.
    All other capture/identity/cookie/exit gates remain the caller's responsibility.
    """
    changed = asyncio.Event()
    listeners = []
    watched = []
    terminal = None
    start = time.monotonic()
    deadline = start + TARGET_PAGE_TIMEOUT
    previous = None

    def emit(state, result):
        nonlocal previous
        if (state, result) == previous:
            return
        previous = state, result
        row = dict(event='capture_page_ready', state=state, result=result,
                   elapsed_ms=max(0, int((time.monotonic() - start) * 1000)))
        with suppress(OSError):
            print(json.dumps(row, separators=(',', ':')),
                  file=_diagnostic_stream or sys.stderr, flush=True)

    def unique_context():
        return len(browser.contexts) == 1 and browser.contexts[0] is context

    def notify(*args):
        nonlocal terminal
        if not unique_context():
            terminal = 'isolation_changed'
        changed.set()

    def closed(*args):
        nonlocal terminal
        terminal = 'isolation_changed'
        changed.set()

    def failed(*args):
        nonlocal terminal
        terminal = 'navigation_failed'
        notify()

    def page_closed(*args):
        nonlocal terminal
        terminal = 'closed'
        notify()

    def listen(obj, event, callback):
        obj.on(event, callback)
        listeners.append((obj, event, callback))

    def watch(page):
        if any(page is item for item in watched):
            return
        watched.append(page)
        def navigated(*args):
            nonlocal terminal
            category = state(page)
            if category not in ('blank', 'official'):
                terminal = category
            notify()
        listen(page, 'framenavigated', navigated)
        listen(page, 'close', page_closed)
        listen(page, 'crash', failed)
        def request_failed(request):
            if request.is_navigation_request() and request.frame == page.main_frame:
                failed()
        listen(page, 'requestfailed', request_failed)

    def created(page):
        watch(page)
        notify()

    def state(page):
        if page.is_closed():
            return 'closed'
        url = page.url
        if url in ('', 'about:blank'):
            return 'blank'
        if url.startswith(('chrome-error://', 'about:neterror')):
            return 'error'
        if not url.startswith('https://chatgpt.com/'):
            return 'external'
        path = url[len('https://chatgpt.com'):].split('?', 1)[0].split('#', 1)[0]
        if path in ('/auth/login', '/auth/login/'):
            return 'login'
        if path in ('/auth/error', '/auth/error/'):
            return 'error'
        return 'official'

    try:
        while True:
            changed.clear()
            if terminal == 'isolation_changed' or not unique_context():
                emit('isolation_changed', 'reject')
                guard_diagnostic('context_count', 'profile_isolation_failed', len(browser.contexts))
                raise ValueError('profile_isolation_failed')
            pages = list(context.pages)
            states = [state(page) for page in pages]
            remaining = deadline - time.monotonic()
            if terminal:
                emit(terminal, 'reject')
            elif listeners and remaining <= 0:
                terminal = 'deadline'
                emit(terminal, 'reject')
            elif 'official' in states:
                emit('official', 'ready')
                return pages[states.index('official')]
            else:
                terminal = next((s for s in states if s != 'blank'), None)
                if terminal:
                    emit(terminal, 'reject')
            if terminal:
                if 'error' in states:
                    await error_page_diagnostic(pages[states.index('error')])
                guard_diagnostic('page_selection', 'chatgpt_page_missing', 1, len(pages))
                raise ValueError('chatgpt_page_missing')
            if remaining <= 0:
                emit('deadline', 'reject')
                guard_diagnostic('page_selection', 'chatgpt_page_missing', 1, len(pages))
                raise ValueError('chatgpt_page_missing')
            emit('blank' if pages else 'empty', 'waiting')
            if not listeners:
                listen(context, 'page', created)
                listen(context, 'close', closed)
            for page in pages:
                watch(page)
            try:
                await asyncio.wait_for(changed.wait(), min(0.1, remaining))
            except TimeoutError:
                # Only this event wait timed out; inspect state/deadline again.
                pass
    finally:
        for obj, event, callback in reversed(listeners):
            obj.remove_listener(event, callback)


async def capture(port, expected_major, timezone):
    async with ObservedPlaywright() as p:
        with phase('capture.connect_cdp'):
            browser = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        if len(browser.contexts) != 1:
            guard_diagnostic('context_count', 'profile_isolation_failed', len(browser.contexts))
            raise ValueError("profile_isolation_failed")
        guard_diagnostic('context_count', 'ok', 1)
        context = browser.contexts[0]
        page = await wait_for_target_page(browser, context)
        guard_diagnostic('page_selection', 'ok', 1, len(context.pages), True)
        with phase('capture.load_dom'):
            await page.wait_for_load_state("domcontentloaded", timeout=30000)
        with phase('capture.identity'):
            data = await page.evaluate("""() => ({user_agent:navigator.userAgent,platform:navigator.platform,
          locale:navigator.language,timezone:Intl.DateTimeFormat().resolvedOptions().timeZone,
          screen_width:screen.width,screen_height:screen.height,viewport_width:innerWidth,
          viewport_height:innerHeight,pixel_ratio:devicePixelRatio,hardware_concurrency:navigator.hardwareConcurrency,
          dark_mode:matchMedia('(prefers-color-scheme: dark)').matches,app_name:'chatgpt.com'})""")
            major = re.search(r"Chrome/(\d+)\.", data["user_agent"])
            if (
                not major
                or int(major[1]) != expected_major
                or "Linux" not in data["user_agent"]
                or data["timezone"] != timezone
            ):
                raise ValueError("browser_identity_mismatch")
        with phase('capture.cookies'):
            cookies = exportable_cookies(await context.cookies("https://chatgpt.com/"))  # Includes HttpOnly ST.
            device = [c["value"] for c in cookies if c["name"] == "oai-did"]
            if len(device) != 1:
                raise ValueError("device_missing")
            data.update(device_id=device[0], fingerprint="chrome" + major[1])
        with phase('capture.exit_trace'):
            trace = await page.evaluate(
                "async () => { const r=await fetch('/cdn-cgi/trace',{cache:'no-store'}); if(!r.ok) throw new Error('trace'); return r.text(); }"
            )
            exit_ip = dict(
                line.split("=", 1) for line in trace.splitlines() if "=" in line
            ).get("ip", "")
            if not exit_ip:
                raise ValueError("exit_ip_missing")
        # Keep complete domain/path/expiry metadata for review2fix validation.
        return {
            "schema_version": 2,
            "cookies": cookies,
            "client_profile": data,
            "user_agent": data["user_agent"],
            "exit_ip": exit_ip,
        }
