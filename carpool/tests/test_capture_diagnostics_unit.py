"""Synthetic capture/ASGI only: no browser, network, configuration or secret reads."""
import asyncio
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def modules(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'deploy/linux-chrome'))
    import capture
    spec = importlib.util.spec_from_file_location('diagnostic_service', ROOT / 'deploy/linux-chrome/service.py')
    service = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(service)
    return capture, service


def records(capsys):
    out = capsys.readouterr()
    assert not out.out
    assert 'PRIVATE_SENTINEL' not in out.err
    rows = [json.loads(line) for line in out.err.splitlines()]
    assert rows
    for row in rows:
        if row['event'] == 'capture_page_ready':
            assert set(row) == {'event', 'state', 'result', 'elapsed_ms'}
            assert row['state'] in ('blank', 'empty', 'official', 'external', 'login',
                                    'error', 'closed', 'navigation_failed',
                                    'isolation_changed', 'deadline')
            assert row['result'] in ('waiting', 'ready', 'reject')
            assert type(row['elapsed_ms']) is int and row['elapsed_ms'] >= 0
        if row['event'] == 'capture_guard':
            assert set(row) == {'event','guard','result','reason','context_count','page_count','chatgpt_page_present'}
            assert row['guard'] in ('context_count','page_selection')
            assert row['result'] in ('ok','reject')
            assert row['reason'] in ('ok','profile_isolation_failed','chatgpt_page_missing')
            assert row['context_count'] in ('zero','one','multiple')
            assert row['page_count'] in ('unknown','zero','one','multiple')
            assert type(row['chatgpt_page_present']) is bool
    rows = [row for row in rows if row['event'] not in ('capture_guard', 'capture_page_ready')]
    for row in rows:
        assert set(row) == {'event', 'phase', 'elapsed_ms', 'outcome', 'timeout_origin'}
        assert row['event'] == 'capture_diagnostic'
        assert isinstance(row['elapsed_ms'], int) and row['elapsed_ms'] >= 0
    return rows


@pytest.mark.parametrize('contexts,error,guard,category', [
    ([], 'profile_isolation_failed', 'context_count', 'zero'),
    ([SimpleNamespace(), SimpleNamespace()], 'profile_isolation_failed', 'context_count', 'multiple'),
    ([SimpleNamespace(pages=[])], 'chatgpt_page_missing', 'page_selection', 'zero'),
    ([SimpleNamespace(pages=[SimpleNamespace(url='about:blank')])], 'chatgpt_page_missing', 'page_selection', 'one'),
])
def test_exact_early_guard_fixed_metadata_preserves_exception(modules, monkeypatch, capsys, contexts,error,guard,category):
    capture,_=modules
    monkeypatch.setattr(capture, 'TARGET_PAGE_TIMEOUT', 0.02, raising=False)
    contexts = [Events(pages=[Events(**vars(p)) for p in c.pages])
                if hasattr(c, 'pages') else c for c in contexts]
    manager=FakeManager()
    async def enter():
        async def connect(*args):return SimpleNamespace(contexts=contexts)
        return SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=connect))
    class EarlyManager:
        async def __aenter__(self):return await enter()
        async def __aexit__(self,*args):manager.closed=True
    monkeypatch.setattr(capture,'async_playwright',EarlyManager)
    with pytest.raises(ValueError,match='^'+error+'$'):
        asyncio.run(capture.capture(9223,150,'UTC'))
    out=capsys.readouterr();assert not out.out and 'about:blank' not in out.err
    rows=[json.loads(s) for s in out.err.splitlines()]
    guards=[r for r in rows if r['event']=='capture_guard']
    assert guards and guards[-1]['guard']==guard and guards[-1]['reason']==error
    assert guards[-1]['result']=='reject'
    assert guards[-1]['context_count' if guard=='context_count' else 'page_count']==category
    assert manager.closed and not any(r.get('phase')=='capture.load_dom' for r in rows)


def test_valid_guard_never_outputs_private_page_url(modules,monkeypatch,capsys):
    capture,_=modules
    monkeypatch.setattr(capture,'async_playwright',FakeManager)
    asyncio.run(capture.capture(9223,150,'UTC'))
    out=capsys.readouterr();assert 'PRIVATE_SENTINEL' not in out.err
    guards=[json.loads(s) for s in out.err.splitlines() if json.loads(s)['event']=='capture_guard']
    assert [r['guard'] for r in guards]==['context_count','page_selection']
    assert all(r['result']=='ok' and r['reason']=='ok' for r in guards)


def test_guard_observation_write_failure_does_not_replace_original_error(modules,monkeypatch):
    capture,_=modules
    class BrokenStream:
        def write(self,*args):raise OSError('PRIVATE_SENTINEL')
    monkeypatch.setattr(capture,'_diagnostic_stream',BrokenStream())
    capture.guard_diagnostic('context_count','profile_isolation_failed',0)
    with pytest.raises(ValueError,match='^profile_isolation_failed$'):
        capture.guard_diagnostic('context_count','profile_isolation_failed',0)
        raise ValueError('profile_isolation_failed')


@pytest.mark.parametrize('args',[
    ('PRIVATE_SENTINEL','ok',1),('context_count','PRIVATE_SENTINEL',1),
    ('context_count','ok','PRIVATE_SENTINEL'),('context_count','ok',True),
    ('page_selection','ok',1,-1),('page_selection','ok',1,1,'PRIVATE_SENTINEL'),
])
def test_guard_rejects_nonfixed_metadata_without_output(modules,capsys,args):
    capture,_=modules
    with pytest.raises(ValueError,match='^invalid_diagnostic_guard$'):
        capture.guard_diagnostic(*args)
    out=capsys.readouterr();assert not out.out and not out.err


class Events(SimpleNamespace):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.listeners = {}

    def on(self, name, callback):
        self.listeners.setdefault(name, []).append(callback)

    def remove_listener(self, name, callback):
        self.listeners[name].remove(callback)

    def emit(self, name, *args):
        for callback in list(self.listeners.get(name, [])):
            callback(*args)

    def is_closed(self):
        return getattr(self, 'closed', False)


class ErrorPage(Events):
    def __init__(self, url, code=None, failure=None):
        super().__init__(url=url)
        self.code, self.failure, self.calls = code, failure, []

    async def wait_for_load_state(self, state, **kwargs):
        self.calls.append('dom')
        assert state == 'domcontentloaded'
        if self.failure:
            raise self.failure

    async def evaluate(self, script):
        self.calls.append('code')
        assert '.error-code' in script and 'location.href' in script
        assert 'fetch' not in script and 'innerText' not in script and 'innerHTML' not in script
        return self.code


@pytest.mark.parametrize('url,code,subtype,expected,reads', [
    ('chrome-error://chromewebdata/', 'ERR_PROXY_CONNECTION_FAILED', 'chrome_error', 'ERR_PROXY_CONNECTION_FAILED', True),
    ('about:neterror?PRIVATE_SENTINEL', 'ERR_NAME_NOT_RESOLVED', 'neterror', 'ERR_NAME_NOT_RESOLVED', True),
    ('https://chatgpt.com/auth/error?PRIVATE_SENTINEL', 'PRIVATE_SENTINEL', 'official_auth_error', 'UNAVAILABLE', False),
    ('https://chatgpt.com/', 'ERR_TIMED_OUT', 'not_error_page', 'UNAVAILABLE', False),
    ('chrome-error://evil.invalid/PRIVATE_SENTINEL', 'ERR_TIMED_OUT', 'not_error_page', 'UNAVAILABLE', False),
    ('chrome-error://chromewebdata/', 'PRIVATE_SENTINEL URL/token', 'chrome_error', 'OTHER', True),
    ('chrome-error://chromewebdata/', 'ERR_CERT_PRIVATE_SENTINEL', 'chrome_error', 'ERR_CERT_OTHER', True),
    ('chrome-error://chromewebdata/', None, 'chrome_error', 'UNAVAILABLE', True),
])
def test_error_subtype_only_inspects_browser_error_code(modules, capsys, url, code, subtype, expected, reads):
    capture, _ = modules
    page = ErrorPage(url, code)
    asyncio.run(capture.error_page_diagnostic(page))
    out = capsys.readouterr()
    assert not out.out and 'PRIVATE_SENTINEL' not in out.err and url not in out.err
    row = json.loads(out.err)
    assert set(row) == {'event', 'subtype', 'error_code'}
    assert row == dict(event='capture_error_page', subtype=subtype, error_code=expected)
    assert page.calls == (['dom', 'code'] if reads else [])


@pytest.mark.parametrize('code', ['ERR_TUNNEL_CONNECTION_FAILED', 'ERR_CONNECTION_RESET',
    'ERR_CERT_AUTHORITY_INVALID', 'ERR_CERT_COMMON_NAME_INVALID', 'ERR_CERT_DATE_INVALID',
    'ERR_CERT_INVALID', 'ERR_NAME_NOT_RESOLVED', 'ERR_TIMED_OUT', 'ERR_ABORTED',
    'ERR_SOCKS_CONNECTION_FAILED', 'ERR_CONNECTION_REFUSED', 'ERR_CONNECTION_CLOSED',
    'ERR_INTERNET_DISCONNECTED', 'ERR_NETWORK_CHANGED'])
def test_error_code_fixed_allowlist(modules, capsys, code):
    capture, _ = modules
    asyncio.run(capture.error_page_diagnostic(ErrorPage('chrome-error://chromewebdata/', code)))
    assert json.loads(capsys.readouterr().err)['error_code'] == code


def test_error_inspection_bounded_and_original_reject_not_replaced(modules, monkeypatch, capsys):
    capture, _ = modules
    page = ErrorPage('chrome-error://chromewebdata/', failure=capture.PlaywrightTimeoutError('PRIVATE_SENTINEL'))
    context = Events(pages=[page])
    with pytest.raises(ValueError, match='^chatgpt_page_missing$'):
        asyncio.run(capture.wait_for_target_page(Events(contexts=[context]), context))
    rows = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert any(r.get('event') == 'capture_error_page' and r['subtype'] == 'chrome_error'
               and r['error_code'] == 'UNAVAILABLE' for r in rows)
    assert any(r.get('reason') == 'chatgpt_page_missing' for r in rows)
    monkeypatch.setattr(capture, 'ERROR_PAGE_DIAGNOSTIC_TIMEOUT', 0.002, raising=False)
    async def stuck(*args, **kwargs):
        await asyncio.Event().wait()
    page.wait_for_load_state = stuck
    asyncio.run(capture.error_page_diagnostic(page))
    assert json.loads(capsys.readouterr().err)['error_code'] == 'UNAVAILABLE'


def test_error_inspection_keeps_cancel_and_unexpected_exception(modules, capsys):
    capture, _ = modules
    for exc in (asyncio.CancelledError(), RuntimeError('PRIVATE_SENTINEL')):
        with pytest.raises(type(exc)):
            asyncio.run(capture.error_page_diagnostic(ErrorPage('chrome-error://chromewebdata/', failure=exc)))
    assert 'PRIVATE_SENTINEL' not in capsys.readouterr().err


@pytest.mark.parametrize('initial', ['ready', 'blank', 'empty'])
def test_target_wait_observes_creation_and_navigation_without_network(modules, monkeypatch, capsys, initial):
    capture, _ = modules
    monkeypatch.setattr(capture, 'TARGET_PAGE_TIMEOUT', 0.05, raising=False)
    page = Events(url='https://chatgpt.com/PRIVATE_SENTINEL' if initial == 'ready' else 'about:blank')
    context = Events(pages=[] if initial == 'empty' else [page])
    browser = Events(contexts=[context])

    async def run():
        def commit():
            if initial == 'empty':
                context.pages.append(page)
                context.emit('page', page)
            page.url = 'https://chatgpt.com/PRIVATE_SENTINEL'
            page.emit('framenavigated', page)
        asyncio.get_running_loop().call_soon(commit)
        assert await capture.wait_for_target_page(browser, context) is page

    asyncio.run(run())
    assert not any(context.listeners.values()) and not any(page.listeners.values())
    out = capsys.readouterr()
    assert not out.out and 'PRIVATE_SENTINEL' not in out.err and 'about:blank' not in out.err
    rows = [json.loads(line) for line in out.err.splitlines()]
    assert any(r.get('event') == 'capture_page_ready' and r['state'] == 'official'
               and r['result'] == 'ready' for r in rows)


@pytest.mark.parametrize('url,state', [
    ('https://auth.openai.com/PRIVATE_SENTINEL', 'external'),
    ('https://chatgpt.com/auth/login', 'login'),
    ('https://chatgpt.com/auth/error?PRIVATE_SENTINEL', 'error'),
    ('chrome-error://chromewebdata/', 'error'),
    ('https://chatgpt.com.evil.invalid/PRIVATE_SENTINEL', 'external'),
    ('https://chatgpt.com:443/PRIVATE_SENTINEL', 'external'),
])
def test_target_wait_rejects_committed_non_target_without_wait(modules, monkeypatch, capsys, url, state):
    capture, _ = modules
    page = ErrorPage(url)
    context = Events(pages=[page])
    browser = Events(contexts=[context])
    async def forbidden(*args):
        pytest.fail('committed non-target must not wait')
    monkeypatch.setattr(capture.asyncio, 'wait_for', forbidden)
    with pytest.raises(ValueError, match='^chatgpt_page_missing$'):
        asyncio.run(capture.wait_for_target_page(browser, context))
    rows = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert any(r.get('event') == 'capture_page_ready' and r['state'] == state
               and r['result'] == 'reject' for r in rows)
    assert not any(context.listeners.values()) and not any(page.listeners.values())


@pytest.mark.parametrize('change', ['missing', 'multiple', 'replaced', 'context_closed',
                                    'page_closed', 'external', 'navigation_failed', 'cancel'])
def test_target_wait_fail_closed_and_detaches_on_lifecycle(modules, monkeypatch, capsys, change):
    capture, _ = modules
    monkeypatch.setattr(capture, 'TARGET_PAGE_TIMEOUT', 0.05, raising=False)
    page = Events(url='about:blank')
    page.main_frame = object()
    context = Events(pages=[page])
    browser = Events(contexts=[context])
    async def run():
        task = asyncio.create_task(capture.wait_for_target_page(browser, context))
        def mutate():
            if change == 'missing': browser.contexts.clear()
            elif change == 'multiple': browser.contexts.append(Events(pages=[]))
            elif change == 'replaced': browser.contexts[:] = [Events(pages=[])]
            elif change == 'context_closed': context.emit('close')
            elif change == 'page_closed':
                page.closed = True
                page.emit('close')
            elif change == 'external':
                page.url = 'https://evil.invalid/PRIVATE_SENTINEL'
                page.emit('framenavigated', page)
            elif change == 'navigation_failed':
                page.emit('requestfailed', SimpleNamespace(
                    is_navigation_request=lambda: True, frame=page.main_frame))
            else: task.cancel()
        asyncio.get_running_loop().call_soon(mutate)
        isolation = change in ('missing', 'multiple', 'replaced', 'context_closed')
        with pytest.raises(asyncio.CancelledError if change == 'cancel' else ValueError,
                           match=None if change == 'cancel' else
                           '^' + ('profile_isolation_failed' if isolation else 'chatgpt_page_missing') + '$'):
            await task
    asyncio.run(run())
    assert not any(context.listeners.values()) and not any(page.listeners.values())
    out = capsys.readouterr()
    assert 'PRIVATE_SENTINEL' not in out.err
    if change == 'navigation_failed':
        assert 'navigation_failed' in out.err
    if change == 'page_closed':
        assert 'closed' in out.err and 'deadline' not in out.err


def test_target_wait_blank_deadline_and_original_property_error(modules, monkeypatch, capsys):
    capture, _ = modules
    monkeypatch.setattr(capture, 'TARGET_PAGE_TIMEOUT', 0.002, raising=False)
    context = Events(pages=[Events(url='about:blank')])
    with pytest.raises(ValueError, match='^chatgpt_page_missing$'):
        asyncio.run(capture.wait_for_target_page(Events(contexts=[context]), context))
    assert 'deadline' in capsys.readouterr().err
    assert not any(context.listeners.values()) and not any(context.pages[0].listeners.values())
    class Broken(Events):
        @property
        def url(self): raise RuntimeError('PRIVATE_SENTINEL')
    context.pages = [Broken()]
    with pytest.raises(RuntimeError, match='^PRIVATE_SENTINEL$'):
        asyncio.run(capture.wait_for_target_page(Events(contexts=[context]), context))
    assert 'PRIVATE_SENTINEL' not in capsys.readouterr().err


@pytest.mark.parametrize('change', ['late_commit', 'external_then_official', 'subresource_failure'])
def test_target_wait_deadline_transient_external_and_subresource_boundary(modules, monkeypatch, capsys, change):
    capture, _ = modules
    clock = [0.0]
    monkeypatch.setattr(capture, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(capture, 'TARGET_PAGE_TIMEOUT', 0.05)
    page = Events(url='about:blank', main_frame=object())
    context = Events(pages=[page])
    async def run():
        def commit():
            if change == 'late_commit':
                clock[0] = 1.0
            if change == 'external_then_official':
                page.url = 'https://evil.invalid/PRIVATE_SENTINEL'
                page.emit('framenavigated', page)
            if change == 'subresource_failure':
                page.emit('requestfailed', SimpleNamespace(is_navigation_request=lambda: False))
                page.emit('requestfailed', SimpleNamespace(is_navigation_request=lambda: True, frame=object()))
            page.url = 'https://chatgpt.com/'
            page.emit('framenavigated', page)
        asyncio.get_running_loop().call_soon(commit)
        if change == 'subresource_failure':
            assert await capture.wait_for_target_page(Events(contexts=[context]), context) is page
        else:
            with pytest.raises(ValueError, match='^chatgpt_page_missing$'):
                await capture.wait_for_target_page(Events(contexts=[context]), context)
    asyncio.run(run())
    assert not any(context.listeners.values()) and not any(page.listeners.values())
    out = capsys.readouterr()
    assert 'PRIVATE_SENTINEL' not in out.err
    if change == 'late_commit': assert 'deadline' in out.err
    if change == 'external_then_official': assert 'external' in out.err and '"ready"' not in out.err


def test_capture_blank_first_commit_reaches_unchanged_identity_cookie_exit_gates(modules, monkeypatch, capsys):
    capture, _ = modules
    class StartingManager(FakeManager):
        async def __aenter__(self):
            p = await super().__aenter__()
            connect = p.chromium.connect_over_cdp
            async def starting(*args):
                browser = await connect(*args)
                context = Events(**vars(browser.contexts[0]))
                page = Events(**vars(context.pages[0]))
                page.url = 'about:blank'
                context.pages = [page]
                browser.contexts = [context]
                def commit():
                    page.url = 'https://chatgpt.com/PRIVATE_SENTINEL'
                    page.emit('framenavigated', page)
                asyncio.get_running_loop().call_soon(commit)
                return browser
            p.chromium.connect_over_cdp = starting
            return p
    manager = StartingManager()
    monkeypatch.setattr(capture, 'async_playwright', lambda: manager)
    assert asyncio.run(capture.capture(9223, 150, 'UTC'))['schema_version'] == 2
    out = capsys.readouterr()
    assert manager.closed and 'PRIVATE_SENTINEL' not in out.err
    rows = [json.loads(line) for line in out.err.splitlines()]
    for name in ('load_dom', 'identity', 'cookies', 'exit_trace'):
        assert any(r.get('phase') == 'capture.' + name and r['outcome'] == 'ok' for r in rows)


class FakeManager:
    def __init__(self, fail=None):
        self.fail, self.closed = fail, False

    async def step(self, phase):
        if self.fail == phase:
            raise RuntimeError('PRIVATE_SENTINEL cookie/profile/url/query')

    async def __aenter__(self):
        async def evaluate(script):
            if 'fetch(' in script:
                await self.step('capture.exit_trace')
                return 'ip=192.0.2.1'
            await self.step('capture.identity')
            return {'user_agent': 'Linux Chrome/150.0', 'timezone': 'UTC'}

        async def load(*a, **kw):
            await self.step('capture.load_dom')

        async def cookies(*a):
            await self.step('capture.cookies')
            return [{'name': 'oai-did', 'value': 'PRIVATE_SENTINEL'}]

        page = Events(url='https://chatgpt.com/PRIVATE_SENTINEL', evaluate=evaluate,
                               wait_for_load_state=load)
        context = SimpleNamespace(pages=[page], cookies=cookies)

        async def connect(*a):
            await self.step('capture.connect_cdp')
            return SimpleNamespace(contexts=[context])  # No browser.close allowed.

        return SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=connect))

    async def __aexit__(self, *exc):
        self.closed = True
        await self.step('capture.playwright_exit')


@pytest.mark.parametrize('failure', [None, 'capture.connect_cdp', 'capture.load_dom',
    'capture.identity', 'capture.cookies', 'capture.exit_trace', 'capture.playwright_exit'])
def test_capture_phase_and_manager_exit_visible(modules, monkeypatch, capsys, failure):
    capture, _ = modules
    manager = FakeManager(failure)
    monkeypatch.setattr(capture, 'async_playwright', lambda: manager)
    if failure:
        with pytest.raises(RuntimeError):
            asyncio.run(capture.capture(9223, 150, 'UTC'))
    else:
        payload = asyncio.run(capture.capture(9223, 150, 'UTC'))
        assert payload['schema_version'] == 2 and payload['cookies'][0]['value'] == 'PRIVATE_SENTINEL'
    rows = records(capsys)
    assert manager.closed
    assert any(r['phase'] == 'capture.playwright_exit' for r in rows)
    if failure:
        assert any(r['phase'] == failure and r['outcome'] == 'error' for r in rows)
    else:
        for phase in ('connect_cdp', 'load_dom', 'identity', 'cookies', 'exit_trace'):
            assert any(r['phase'] == 'capture.' + phase and r['outcome'] == 'ok' for r in rows)


@pytest.mark.parametrize('origin', ['deadline', 'operation', 'cancelled'])
def test_timeout_origin_is_not_guessed(modules, monkeypatch, capsys, origin):
    _, service = modules
    runtime = object.__new__(service.Runtime)
    runtime.current = {'cdp_port': 9223, 'major': 150, 'timezone': 'PRIVATE_SENTINEL'}
    runtime.clients = set()
    runtime.usable = lambda: True

    async def capture(*args):
        if origin == 'operation':
            raise TimeoutError('PRIVATE_SENTINEL')
        if origin == 'cancelled':
            raise asyncio.CancelledError('PRIVATE_SENTINEL')
        await asyncio.Event().wait()

    monkeypatch.setattr(service, 'capture', capture)
    monkeypatch.setattr(service, 'CAPTURE_TIMEOUT', 0.001)
    with pytest.raises(asyncio.CancelledError if origin == 'cancelled' else TimeoutError):
        asyncio.run(runtime.export())
    assert runtime.current['capturing'] is False
    rows = records(capsys)
    expected = {'deadline': 'runtime_capture_deadline', 'operation': 'operation_timeout',
                'cancelled': 'none'}[origin]
    assert any(r['timeout_origin'] == expected for r in rows)
    if origin == 'cancelled':
        assert not any(r['timeout_origin'] == 'runtime_capture_deadline' for r in rows)


def test_unit_only_enables_filtered_diagnostic_stderr():
    text = (ROOT / 'deploy/linux-chrome/chatshare-linux-chrome@.service').read_text()
    assert 'StandardOutput=null' in text and 'StandardError=journal' in text
    assert '--safe-diagnostics' in text


def test_phase_allowlist_and_monotonic_without_secret_reads(modules, monkeypatch, capsys):
    capture, _ = modules
    monkeypatch.setattr(Path, 'open', lambda *a, **kw: pytest.fail('secret read'))
    ticks = iter([10.0, 10.125])
    monkeypatch.setattr(capture.time, 'monotonic', lambda: next(ticks))
    with capture.phase('capture.cookies'):
        pass
    rows = records(capsys)
    assert rows[-1]['elapsed_ms'] == 125
    with pytest.raises(ValueError):
        with capture.phase('PRIVATE_SENTINEL'):
            pass


def test_only_fixed_json_can_reach_saved_stderr_channel():
    script = '''
import os,sys
import capture
capture.enable_safe_diagnostics()
assert not os.get_inheritable(capture._diagnostic_stream.fileno())
print('PRIVATE_SENTINEL',file=sys.stderr)
os.write(2,b'PRIVATE_SENTINEL\\n')
with capture.phase('capture.cookies'):
    pass
raise RuntimeError('PRIVATE_SENTINEL')
'''
    result = subprocess.run([sys.executable, '-c', script],
        cwd=ROOT / 'deploy/linux-chrome', capture_output=True, text=True, timeout=5)
    assert result.returncode != 0 and result.stdout == ''
    assert 'PRIVATE_SENTINEL' not in result.stderr
    rows = [json.loads(line) for line in result.stderr.splitlines()]
    assert [r['outcome'] for r in rows] == ['begin', 'ok']


@pytest.mark.parametrize('failure', [False, True])
def test_asgi_refresh_cleanup_and_payload_unchanged(modules, monkeypatch, capsys, failure):
    import httpx
    _, service = modules
    calls = []

    async def open_session(data):
        calls.append('open')
        assert data['profile_id'] == 'PRIVATE_SENTINEL'
        if failure:
            raise TimeoutError('PRIVATE_SENTINEL')

    async def export():
        calls.append('export')
        return {'synthetic': True}

    async def close():
        calls.append('close')

    runtime = SimpleNamespace(lock=asyncio.Lock(), current=None, open=open_session,
                              export=export, close=close)
    monkeypatch.setattr(service, 'Runtime', lambda cfg: runtime)
    app = service.create_app({'api_key': 'PRIVATE_SENTINEL'})

    async def request():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            return await client.post('/profiles/PRIVATE_SENTINEL/capture', json={},
                headers={'Authorization': 'Bearer PRIVATE_SENTINEL'})

    response = asyncio.run(request())
    assert response.status_code == (504 if failure else 200)
    assert response.json() == ({'error': 'chrome_service_timeout'} if failure else {'synthetic': True})
    assert calls == (['open', 'close'] if failure else ['open', 'export', 'close'])
    assert not runtime.lock.locked()
    rows = records(capsys)
    assert any(r['phase'] == 'runtime.cleanup' and r['outcome'] == 'ok' for r in rows)
    assert any(r['phase'] == 'runtime.lock_wait' and r['outcome'] == 'ok' for r in rows)


@pytest.mark.parametrize('stuck_phase', ['capture.connect_cdp', 'capture.load_dom',
    'capture.identity', 'capture.cookies', 'capture.exit_trace', 'capture.playwright_exit'])
def test_runtime_deadline_identifies_interrupted_phase_and_manager_exit(
        modules, monkeypatch, capsys, stuck_phase):
    capture, service = modules
    manager = FakeManager()

    async def stuck(phase):
        if phase == stuck_phase:
            await asyncio.Event().wait()

    manager.step = stuck
    monkeypatch.setattr(capture, 'async_playwright', lambda: manager)
    runtime = object.__new__(service.Runtime)
    runtime.current = {'cdp_port': 9223, 'major': 150, 'timezone': 'UTC'}
    runtime.clients = set()
    runtime.usable = lambda: True
    monkeypatch.setattr(service, 'CAPTURE_TIMEOUT', 0.005)
    with pytest.raises(TimeoutError):
        asyncio.run(runtime.export())
    assert manager.closed and runtime.current['capturing'] is False
    rows = records(capsys)
    assert any(r['phase'] == stuck_phase and r['outcome'] == 'cancelled' for r in rows)
    assert any(r['phase'] == 'capture.playwright_exit' for r in rows)
    assert any(r['phase'] == 'runtime.capture' and
               r['timeout_origin'] == 'runtime_capture_deadline' for r in rows)


def test_logging_io_error_cannot_skip_original_failure_or_cleanup(modules, monkeypatch):
    capture, _ = modules

    class BrokenStream:
        def write(self, value):
            raise OSError('PRIVATE_SENTINEL')

    monkeypatch.setattr(capture, '_diagnostic_stream', BrokenStream())
    manager = FakeManager('capture.identity')
    monkeypatch.setattr(capture, 'async_playwright', lambda: manager)
    with pytest.raises(RuntimeError):
        asyncio.run(capture.capture(9223, 150, 'UTC'))
    assert manager.closed


def test_playwright_operation_timeout_not_runtime_deadline(modules, monkeypatch, capsys):
    capture, _ = modules
    manager = FakeManager()

    async def fail(phase):
        if phase == 'capture.load_dom':
            raise capture.PlaywrightTimeoutError('PRIVATE_SENTINEL')

    manager.step = fail
    monkeypatch.setattr(capture, 'async_playwright', lambda: manager)
    with pytest.raises(capture.PlaywrightTimeoutError):
        asyncio.run(capture.capture(9223, 150, 'UTC'))
    rows = records(capsys)
    assert any(r['phase'] == 'capture.load_dom' and r['timeout_origin'] == 'operation_timeout' for r in rows)
    assert manager.closed
