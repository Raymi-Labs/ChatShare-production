"""Account-bound official bootstrap: exercise auth, HTML and cache as one path."""
import asyncio
import json

import pytest

from gateway import frontend_sync as frontend


@pytest.fixture
def upstream(monkeypatch, tmp_path, make_access_token):
    monkeypatch.setattr(frontend, "SESSION_ARCHIVE_DIR", tmp_path)
    monkeypatch.setattr(frontend, "SESSION_COOKIE_FILE", str(tmp_path / "missing-cookie"))
    frontend.invalidate_frontend_cache()
    state = {"calls": [], "version": 1, "wrong_account": False, "logged_in": True, "feature": False,
             "devices": [], "refreshes": [], "issued_at": 1700000000, "challenge_once": False}
    for name in ("a", "b"):
        record = {"account": {"id": name}, "sessionToken": "cookie-" + name}
        (tmp_path / (name + ".json")).write_text(json.dumps(record))

    class Response:
        status_code = 200

        def __init__(self, data=None, text=""):
            self.data, self.text = data, text
            self.headers = {'cf-mitigated': 'challenge'} if text == 'cf challenge' else {}
            if text == 'cf challenge':
                self.status_code = 403

        def json(self):
            return self.data

    class Session:
        def __init__(self, **kwargs):
            self.cookies = self
            self.values = {}

        def set(self, name, value, **kwargs):
            self.values[name] = value

        def items(self):
            return self.values.items()

        def get(self, url, **kwargs):
            name = self.values["__Secure-next-auth.session-token"].removeprefix("cookie-")
            state["calls"].append((name, url))
            state.setdefault('requests', []).append((url, dict(kwargs.get('headers', {})), dict(self.values)))
            if url == "https://chatgpt.com/":
                state["root_cookies"] = dict(self.values)
            if url.endswith('/api/auth/session') and state.get('challenge_once'):
                state['challenge_once'] = False
                return Response({}, text='cf challenge')
            if url.endswith('/api/auth/session'):
                # 真实的 ``/api/auth/session`` 每次读取都会签发一个新的 accessToken。
                # 镜像**不再**用 ``?refresh=true`` 表达「要一份新的」—— 那个参数对抓取来的
                # 会话 cookie 一律失败（见 frontend_sync._fetch_official_html_sync），
                # 所以「新」在这里由 iat 单调递增表达。记录每次读取以便断言回源次数。
                state['refreshes'].append((name, dict(kwargs.get('params') or {})))
                state['issued_at'] += 1
            account = "intruder" if state["wrong_account"] else name
            session = {"user": {"id": "u-" + account},
                       "account": {"id": account, "planType": "plus", "hasFloraFeature": state['feature']},
                       "accessToken": make_access_token(account_id=account, user_id="u-" + account,
                                                       iat=state['issued_at']),
                       "sessionToken": "private-cookie"}
            stage = 'auth' if url.endswith('/api/auth/session') else 'html'
            if state.get('invalid_expiry_at') == stage:
                session['accessToken'] = make_access_token(
                    account_id=account, user_id='u-' + account, exp=state['invalid_expiry'])
            if state.get('session_error_at') == stage:
                session['error'] = 'RefreshAccessTokenError'
            if url.endswith("/api/auth/session"):
                self.values.setdefault('oai-did', 'device-' + str(len(state['calls'])))
                state['devices'].append(self.values['oai-did'])
                return Response(session)
            bootstrap = {"authStatus": "logged_in" if state["logged_in"] else "logged_out",
                         "session": session, "flags": {"experiment": name, "build": state["version"]}}
            if state.get('merged') and url == 'https://chatgpt.com/':
                bootstrap.update(auth={}, homeModePreferences={})
            html = '<script type="application/json" id="client-bootstrap">' + json.dumps(bootstrap) + '</script>'
            if url.endswith('/gpts/mine'):
                bootstrap['entryContext'] = {'webSurface': 'core_web'}
                if state.get('wrong_classic_account'):
                    bootstrap['session']['account']['id'] = 'intruder'
                table = [{'_1': 2}, 'loaderData', {'_3': 4, '_5': -5}, 'root', {}, 'routes/gpts.mine']
                html = ('<script id="client-bootstrap">' + json.dumps(bootstrap) + '</script>'
                        '<script>window.__reactRouterContext.streamController.enqueue('
                        + json.dumps(json.dumps(table) + '\n') + ');</script>'
                        '<script type="module">window.__reactRouterRouteModules = '
                        '{"root":route0,"routes/gpts.mine":route1};</script>')
            return Response(text=html)

        def close(self):
            pass

    monkeypatch.setattr(frontend.cffi_requests, "Session", Session)
    return state


def fetch(name, make_access_token):
    token = make_access_token(account_id=name, user_id="u-" + name)
    return asyncio.run(frontend.get_frontend_template(token, token, {}))


def test_same_tier_a_b_a_and_hot_cache(upstream, make_access_token):
    a = fetch("a", make_access_token)
    b = fetch("b", make_access_token)
    assert '"experiment": "a"' in a
    assert '"experiment": "b"' in b
    assert fetch("a", make_access_token) == a
    assert len(upstream["calls"]) == 4


def test_auth_challenge_is_retried_once(upstream, make_access_token):
    upstream['challenge_once'] = True
    assert '"experiment": "a"' in fetch('a', make_access_token)
    assert [url for _, url in upstream['calls'] if url.endswith('/api/auth/session')] == [
        'https://chatgpt.com/api/auth/session', 'https://chatgpt.com/api/auth/session']


@pytest.mark.parametrize('stage', ['auth', 'html'])
@pytest.mark.parametrize('expiry', [1, None, 'not-a-timestamp', float('inf')])
def test_invalid_upstream_token_expiry_never_publishes_frontend(
        upstream, make_access_token, stage, expiry):
    token = make_access_token(account_id='a', user_id='u-a')
    fetch('a', make_access_token)
    upstream.update(invalid_expiry_at=stage, invalid_expiry=expiry)
    with pytest.raises(frontend.FrontendSessionError):
        asyncio.run(frontend.refresh_cached_frontend(token, token, {}, refresh=True))
    assert frontend.get_cached_frontend(token, token) is None
    assert frontend.get_session_cookie(token, token) == {}


def test_expiry_refetches_build_and_permissions(upstream, make_access_token, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(frontend.time, "monotonic", lambda: clock[0])
    before = fetch("a", make_access_token)
    upstream["version"] = 2
    upstream['feature'] = True
    clock[0] += frontend.TEMPLATE_TTL + 1
    after = fetch("a", make_access_token)
    assert before != after
    assert '"build": 2' in after
    assert '"hasFloraFeature": true' in after
    assert len(upstream["calls"]) == 4


def test_refresh_retains_verified_device_but_new_source_discards_it(
        upstream, make_access_token, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(frontend.time, 'monotonic', lambda: clock[0])
    fetch('a', make_access_token)
    fetch('b', make_access_token)
    clock[0] += frontend.TEMPLATE_TTL + 1
    fetch('a', make_access_token)
    assert upstream['devices'][2] == upstream['devices'][0]
    assert upstream['devices'][2] != upstream['devices'][1]
    token = make_access_token(account_id='a', user_id='u-a')
    asyncio.run(frontend.get_frontend_template(token, token, {'proxy_url': 'changed'}))
    assert upstream['devices'][3] != upstream['devices'][0]


def test_replaced_archive_does_not_reuse_previous_website_cookies(
        upstream, make_access_token, monkeypatch):
    fetch('a', make_access_token)
    path = frontend.SESSION_ARCHIVE_DIR / 'a.json'
    path.write_text(json.dumps({'account': {'id': 'a'}, 'sessionToken': 'replacement-cookie'}))
    seen = []

    def new_source(cookies, account_id, fingerprint):
        seen.append(dict(cookies))
        raise frontend.FrontendSessionError('Replacement session rejected')

    monkeypatch.setattr(frontend, '_fetch_official_html_sync', new_source)
    with pytest.raises(frontend.FrontendSessionError):
        fetch('a', make_access_token)
    assert seen == [{'__Secure-next-auth.session-token': 'replacement-cookie'}]
    token = make_access_token(account_id='a', user_id='u-a')
    assert frontend.get_cached_frontend(token, token) is None


def test_backend_refresh_observes_proxy_change_even_with_hot_template(
        upstream, make_access_token):
    fetch('a', make_access_token)
    token = make_access_token(account_id='a', user_id='u-a')
    context = asyncio.run(frontend.refresh_cached_frontend(token, token, {'proxy_url': 'new'}))
    assert context['fingerprint'] == {'proxy_url': 'new'}
    assert len(upstream['calls']) == 4


@pytest.mark.parametrize('warm', [False, True])
def test_explicit_refresh_obtains_new_access_token_even_with_hot_cache(
        upstream, make_access_token, warm):
    token = make_access_token(account_id='a', user_id='u-a')
    if warm:
        fetch('a', make_access_token)
    before = frontend.get_cached_frontend(token, token)
    reads_before = len(upstream['refreshes'])

    async def run():
        return await asyncio.gather(*(frontend.refresh_cached_frontend(
            token, token, {}, refresh=True) for _ in range(4)))

    contexts = asyncio.run(run())
    # 显式 refresh 必须真的向上游要一份新签发的 accessToken；4 个并发请求合并成一次回源。
    assert len(upstream['refreshes']) - reads_before == 1
    renewed = [context['session']['accessToken'] for context in contexts]
    assert len(set(renewed)) == 1, '并发刷新必须收敛到同一个上下文'
    if before is not None:
        assert renewed[0] != before['session']['accessToken']
    for context in contexts:
        assert context['account_id'] == 'a'


def test_explicit_refresh_never_asks_upstream_to_renew_the_session(
        upstream, make_access_token):
    """抓取来的会话 cookie 没有可续期的 refresh_token，``?refresh=true`` 只会换回错误。

    2026-09-14 生产实测：同一个**完全有效**的会话 cookie，带该参数 100% 失败
    （``Website session renewal failed``）。所以镜像必须在本地表达「重取」，
    绝不把它透给上游。
    """
    token = make_access_token(account_id='a', user_id='u-a')
    asyncio.run(frontend.refresh_cached_frontend(token, token, {}, refresh=True))
    session_reads = [url for name, url in upstream['calls'] if url.endswith('/api/auth/session')]
    assert session_reads, 'refresh 必须真的回源读取一次会话'
    assert all('refresh' not in url for url in session_reads)
    assert upstream['refreshes'] == [('a', {})]


def test_explicit_refresh_error_does_not_publish_success_or_stale_token(
        upstream, make_access_token):
    token = make_access_token(account_id='a', user_id='u-a')
    fetch('a', make_access_token)
    upstream['session_error_at'] = 'auth'
    with pytest.raises(frontend.FrontendSessionError):
        asyncio.run(frontend.refresh_cached_frontend(token, token, {}, refresh=True))
    assert frontend.get_cached_frontend(token, token) is None


def test_expired_cached_access_token_renews_before_business_use(
        upstream, make_access_token, monkeypatch):
    token = make_access_token(account_id='a', user_id='u-a')
    fetch('a', make_access_token)
    cached = frontend.get_cached_frontend(token, token)['session']['accessToken']
    reads_before = len(upstream['refreshes'])
    # 缓存里的 accessToken 一旦过期，业务使用前必须先换一份新签发的。
    monkeypatch.setattr(frontend, '_access_token_current', lambda value: value != cached)
    renewed = asyncio.run(frontend.verified_access_token(token))
    assert renewed != cached
    assert len(upstream['refreshes']) - reads_before == 1


def test_ordinary_request_joins_pending_explicit_renewal(
        upstream, make_access_token, monkeypatch):
    token = make_access_token(account_id='a', user_id='u-a')
    fetch('a', make_access_token)
    original = frontend.run_in_threadpool

    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def delayed(*args, **kwargs):
            started.set()
            await release.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(frontend, 'run_in_threadpool', delayed)
        renewal = asyncio.create_task(frontend.get_frontend_template(token, token, {}, refresh=True))
        await started.wait()
        ordinary = asyncio.create_task(frontend.get_frontend_template(token, token, {}))
        await asyncio.sleep(0)
        assert not ordinary.done()
        release.set()
        assert await ordinary == await renewal

    asyncio.run(run())
    assert len(upstream['calls']) == 4


@pytest.mark.parametrize("failure", ["wrong_account", "logged_out", "missing"])
def test_invalid_session_never_uses_other_account(upstream, make_access_token, failure):
    fetch("a", make_access_token)
    upstream["wrong_account"] = failure == "wrong_account"
    upstream["logged_in"] = failure != "logged_out"
    with pytest.raises(frontend.FrontendSessionError):
        fetch("missing" if failure == "missing" else "b", make_access_token)


def test_revoked_context_is_not_returned_after_failed_revalidation(upstream, make_access_token, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(frontend.time, 'monotonic', lambda: clock[0])
    fetch('a', make_access_token)
    clock[0] += frontend.TEMPLATE_TTL + 1
    upstream['logged_in'] = False
    token = make_access_token(account_id='a', user_id='u-a')
    for _ in range(2):
        with pytest.raises(frontend.FrontendSessionError):
            asyncio.run(frontend.refresh_cached_frontend(token, token, {}))
        assert frontend.get_cached_frontend(token, token) is None
        assert frontend.get_session_cookie(token, token) == {}


@pytest.mark.parametrize('stage', ['auth', 'html'])
def test_http_200_session_error_rejects_matching_account_and_stale_cache(
        upstream, make_access_token, monkeypatch, stage):
    clock = [100.0]
    monkeypatch.setattr(frontend.time, 'monotonic', lambda: clock[0])
    fetch('a', make_access_token)
    clock[0] += frontend.TEMPLATE_TTL + 1
    token = make_access_token(account_id='a', user_id='u-a')
    upstream['session_error_at'] = stage
    with pytest.raises(frontend.FrontendSessionError):
        asyncio.run(frontend.refresh_cached_frontend(token, token, {}))
    assert frontend.get_cached_frontend(token, token) is None
    assert frontend.get_session_cookie(token, token) == {}


def test_simultaneous_cold_requests_fetch_one_bootstrap(upstream, make_access_token):
    token = make_access_token(account_id='a', user_id='u-a')
    async def run():
        return await asyncio.gather(*(frontend.get_frontend_template(token, token, {}) for _ in range(6)))
    result = asyncio.run(run())
    assert len(set(result)) == 1
    assert len(upstream['calls']) == 2


def test_invalidation_rejects_inflight_old_bootstrap(upstream, make_access_token, monkeypatch):
    token = make_access_token(account_id='a', user_id='u-a')
    original = frontend.run_in_threadpool

    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def delayed(*args):
            result = await original(*args)
            started.set()
            await release.wait()
            return result

        monkeypatch.setattr(frontend, 'run_in_threadpool', delayed)
        pending = asyncio.create_task(frontend.get_frontend_template(token, token, {}))
        await started.wait()
        frontend.invalidate_frontend_cache()
        release.set()
        with pytest.raises(frontend.FrontendSessionError):
            await pending
        assert frontend.get_cached_frontend(token, token) is None

    asyncio.run(run())


def test_new_context_cannot_be_overwritten_by_slower_old_fetch(upstream, make_access_token, monkeypatch):
    token = make_access_token(account_id='a', user_id='u-a')
    original = frontend.run_in_threadpool

    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def delayed(func, cookies, account_id, fingerprint):
            result = await original(func, cookies, account_id, fingerprint)
            if fingerprint['proxy_url'] == 'old':
                started.set()
                await release.wait()
            return result

        monkeypatch.setattr(frontend, 'run_in_threadpool', delayed)
        pending = asyncio.create_task(frontend.get_frontend_template(token, token, {'proxy_url': 'old'}))
        await started.wait()
        upstream['version'] = 2
        current = await frontend.get_frontend_template(token, token, {'proxy_url': 'new'})
        release.set()
        # 慢的那次不许覆盖新上下文 —— 缓存必须留下 build 2。
        # 但它也没有理由让调用方失败：它要的是「这个账号能用的页面」，
        # 已经赢下的那份正好就是，所以把赢家交给它，而不是抛 503。
        assert await pending == current
        assert '"build": 2' in current
        assert frontend.get_cached_frontend(token, token)['html'] == current

    asyncio.run(run())


def test_chat_reuses_verified_website_auth_without_second_session_exchange(
        upstream, make_access_token, monkeypatch, db):
    from chatgpt import authorization
    import utils.globals as globals
    req = 'sess-cookie-a'
    access = make_access_token(account_id='a', user_id='u-a')
    db.upsert_account(req, plan_type='plus', status='healthy')
    monkeypatch.setattr(globals, 'error_token_list', [])
    asyncio.run(frontend.get_frontend_template(req, access, {}))
    verified = frontend.get_cached_frontend(req, access)['session']['accessToken']
    async def unexpected_refresh(*args, **kwargs):
        pytest.fail('chat must reuse the account authentication already verified for its page')
    monkeypatch.setattr(authorization, 'sess2ac', unexpected_refresh)
    assert asyncio.run(authorization.verify_token(req)) == verified
    db.upsert_account(req, status='disabled')
    from fastapi import HTTPException
    before = len(upstream['calls'])
    with pytest.raises(HTTPException) as exc:
        asyncio.run(authorization.verify_token(req))
    assert exc.value.status_code == 401
    assert len(upstream['calls']) == before


def test_explicit_refresh_returns_current_context_after_durable_cookie_rotation(
        upstream, make_access_token, monkeypatch, db):
    original_session = frontend.cffi_requests.Session

    class RotatingSession(original_session):
        def get(self, url, **kwargs):
            response = super().get(url, **kwargs)
            if url == 'https://chatgpt.com/':
                self.values['__Secure-next-auth.session-token'] = 'cookie-a-rotated'
            return response

    monkeypatch.setattr(frontend.cffi_requests, 'Session', RotatingSession)
    req = 'sess-cookie-a'
    access = make_access_token(account_id='a', user_id='u-a')
    db.upsert_account(req, plan_type='plus', status='healthy')
    aid = db.get_account(req)['account_id']
    context = asyncio.run(frontend.refresh_cached_frontend(req, access, {}, refresh=True))
    assert context is not None and context['stable_account_id'] == aid
    current = db.get_account_snapshot(account_id=aid)
    assert current['token'] == 'sess-cookie-a-rotated'
    assert frontend.get_cached_frontend(req, access) is None
    before = len(upstream['calls'])
    assert asyncio.run(frontend.verified_access_token(current['token'])) == context['session']['accessToken']
    assert len(upstream['calls']) == before


def test_static_shell_composes_distinct_account_bootstrap():
    html_a = '<html><script id="client-bootstrap">{"session":{"account":{"id":"a"}}}</script></html>'
    html_b = '<html><script id="client-bootstrap">{"session":{"account":{"id":"b"}}}</script></html>'
    shell = frontend._static_shell(html_a)
    assert shell == frontend._static_shell(html_b)
    assert '"id":"a"' in frontend.compose_frontend({'html': html_a, 'static_shell': shell})
    assert '"id":"b"' in frontend.compose_frontend({'html': html_b, 'static_shell': shell})


# ---------------------------------------------------------------------------
# 号池里 pro 账号的形态：``accounts.token`` = ``sess-<__Secure-next-auth.session-token>``
#
# 2026-09-14：三个 pro 账号对任何对话都返回 503 ``Account website session unavailable``，
# 而两个 plus 账号正常。根因不在凭据 —— 对生产库实测，三条 pro 的会话 cookie 对上游
# 都返回 200 并换出新签发的 accessToken。503 来自 ``sess-`` 这条凭据路径上的两个缺陷：
#   1. ``?refresh=true``：抓取来的会话 cookie 没有可续期的 refresh_token，上游一律以
#      ``{"error": ...}`` 回答，于是「刷新」必然失败；
#   2. 并发的同键重取互相清掉 inflight 记录，失败发生在一次**成功**的回源之后。
# 下面这些用例把这两条钉住。
# ---------------------------------------------------------------------------

def test_session_cookie_credential_carries_the_account_without_an_archive(
        upstream, make_access_token, monkeypatch, tmp_path):
    """``sess-`` 凭据自带账号身份，不依赖 ``account-sessions`` 归档。

    pro 账号在归档目录里没有匹配文件（归档只覆盖两个 plus），凭据路径必须
    在 ``_credentials`` 里对 ``sess-`` 短路，而不是去找一份不存在的归档。
    """
    empty = tmp_path / 'no-archives'
    empty.mkdir()
    monkeypatch.setattr(frontend, 'SESSION_ARCHIVE_DIR', empty)
    req = 'sess-cookie-a'
    access = make_access_token(account_id='a', user_id='u-a')
    html = asyncio.run(frontend.get_frontend_template(req, access, {}))
    assert '"experiment": "a"' in html
    assert frontend.get_cached_frontend(req, access)['account_id'] == 'a'
    assert frontend.get_session_cookie(req, access)[
        '__Secure-next-auth.session-token'] == 'cookie-a'


def test_session_cookie_credential_refreshes_without_upstream_renewal(
        upstream, make_access_token):
    """``refresh=True`` 对 ``sess-`` 凭据只做本地重取，绝不向上游要「续期」。

    这条断言直接对应生产故障：带着 ``?refresh=true`` 的刷新对有效凭据也 100% 返回
    ``Website session renewal failed``，而浏览器自己的 ``/api/auth/session?refresh=true``
    正好会走到这里。
    """
    req = 'sess-cookie-a'
    access = make_access_token(account_id='a', user_id='u-a')
    asyncio.run(frontend.get_frontend_template(req, access, {}))
    reads_before = len(upstream['refreshes'])
    context = asyncio.run(frontend.refresh_cached_frontend(req, access, {}, refresh=True))
    assert context is not None and context['account_id'] == 'a'
    assert len(upstream['refreshes']) - reads_before == 1, '显式刷新必须真的回源一次'
    assert upstream['refreshes'][-1][1] == {}, '不得把续期形状带给上游'
    assert all('refresh' not in url for _name, url in upstream['calls'])


def test_expired_session_cookie_access_token_renews_instead_of_503(
        upstream, make_access_token, monkeypatch, db):
    """缓存 accessToken 过期时，``sess-`` 账号换新而不是 503。

    这是「付费档位静默全废」的那条链路：``verified_access_token`` 一旦认为缓存里的
    accessToken 过期就带 ``refresh=True``，而在修复前那个参数必然让上游报错，
    于是每一次凭据轮换窗口都会 503。
    """
    from chatgpt import authorization
    import utils.globals as globals
    req = 'sess-cookie-a'
    access = make_access_token(account_id='a', user_id='u-a')
    db.upsert_account(req, plan_type='pro', status='healthy')
    monkeypatch.setattr(globals, 'error_token_list', [])
    asyncio.run(frontend.get_frontend_template(req, access, {}))
    cached = frontend.get_cached_frontend(req, access)['session']['accessToken']
    monkeypatch.setattr(frontend, '_access_token_current', lambda value: value != cached)
    assert asyncio.run(authorization.verify_token(req)) != cached


def test_concurrent_revalidation_of_one_account_never_503s(
        upstream, make_access_token, monkeypatch):
    """同一个账号的并发重取（旧指纹 + 新指纹）不得互相把对方变成 503。

    生产的形状：``verify_token`` 用缓存里记的指纹，``_upstream_context`` 用
    ``get_fp(req_token)`` 当场取的新指纹（antiban 会在请求到达时扩写它），两者
    context_hash 不同，后到者把先到者的 inflight 记录清掉，先到者就在一次
    **成功**的回源之后抛 ``Website context changed during authentication``。
    """
    req = 'sess-cookie-a'
    access = make_access_token(account_id='a', user_id='u-a')
    asyncio.run(frontend.get_frontend_template(req, access, {}))
    original = frontend.run_in_threadpool

    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def delayed(func, cookies, account_id, fingerprint):
            result = await original(func, cookies, account_id, fingerprint)
            if fingerprint.get('proxy_url') == 'old':
                started.set()
                await release.wait()
            return result

        monkeypatch.setattr(frontend, 'run_in_threadpool', delayed)
        old = asyncio.create_task(
            frontend.get_frontend_template(req, access, {'proxy_url': 'old'}))
        await started.wait()
        new = asyncio.create_task(
            frontend.get_frontend_template(req, access, {'proxy_url': 'new'}))
        await asyncio.sleep(0)
        release.set()
        return await asyncio.gather(old, new)

    old_html, new_html = asyncio.run(run())
    assert old_html and new_html, '两边都必须拿到页面，而不是 503'


def test_official_root_requests_chat_surface(upstream, make_access_token):
    token = make_access_token(account_id="a", user_id="u-a")
    asyncio.run(frontend.get_frontend_template(token, token, {}))
    cookies = upstream["root_cookies"]
    assert cookies["oai-chat-surface-mode"] == "chatgpt"
    assert int(cookies["oai-chat-surface-mode-chat-override-expires-at"]) > int(frontend.time.time() * 1000)


def test_merged_account_uses_its_own_verified_classic_chat_shell(upstream, make_access_token):
    upstream['merged'] = True
    token = make_access_token(account_id='a', user_id='u-a')
    html = asyncio.run(frontend.get_frontend_template(token, token, {}))
    assert upstream['calls'][-1] == ('a', 'https://chatgpt.com/gpts/mine')
    assert 'routes/_conversation._index' in html
    assert 'routes/gpts.mine":route1' not in html
    assert frontend.get_cached_frontend(token, token)['session']['account']['id'] == 'a'


def test_classic_shell_revalidates_account_identity(upstream, make_access_token):
    upstream.update(merged=True, wrong_classic_account=True)
    token = make_access_token(account_id='a', user_id='u-a')
    with pytest.raises(frontend.FrontendSessionError):
        asyncio.run(frontend.get_frontend_template(token, token, {}))
    assert frontend.get_cached_frontend(token, token) is None


@pytest.mark.parametrize('merged', [False, True])
def test_chinese_locale_is_requested_before_shell_enters_cache(upstream, make_access_token, merged):
    upstream['merged'] = merged
    cold = fetch('a', make_access_token)
    requests = list(upstream['requests'])
    for url, headers, cookies in requests:
        assert headers['Accept-Language'] == 'zh-CN,zh;q=0.9'
        assert headers['oai-language'] == 'zh-CN'
        assert cookies['oai-locale'] == 'zh-CN'
    assert fetch('a', make_access_token) == cold
    assert upstream['requests'] == requests, 'Hot cache must reuse the Chinese upstream shell'
    if merged:
        assert any(url.endswith('/gpts/mine') for url, _, _ in requests)
