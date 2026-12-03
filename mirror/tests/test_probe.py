"""探活端点：**用这个号自己的那套东西**问两个问题。

这份文件存在的理由是一条实测出来的教训：另写一个体检客户端，量的就是另一个
东西。2026-10-16，同一个号在镜像是好的、在体检工具里是死的——差别只在 UA。
所以探活必须从 `Gate` 里发出去：同一个 cookie 罐、同一个出口、同一个指纹。

它也是「软限流」和「会话死了」分开的依据：页面匿名但 `/backend-api/me` 答 200，
说明会话还在，只是文档那一趟被降级了；两个都拒才是会话失效。
"""
from __future__ import annotations

from dataclasses import replace

import pytest
import pytest_asyncio
from mirror.accounts import Account, StaticAccounts
from mirror.app import create_app
from mirror.config import Settings
from mirror.pool import Pool

from tests.conftest import ACCOUNT, _serve
from tests.fake_upstream import OUR_COOKIE, FakeUpstream

OTHER = "acc-other"
KEY = "test-key"

# 一份匿名页：能打开发送，但没有账号自己的东西。真实上游对「会话在、文档被降级」
# 就是给这个形状。
ANON_PAGE = b"<!doctype html><html><body>sign in</body></html>"


def _account(account_id: str, cookie: str, ua: str) -> Account:
    return Account(
        account_id=account_id,
        plan="plus",
        cookies={"__Secure-next-auth.session-token": cookie},
        user_agent=ua,
        originator="chatgpt.com",
        access_token=f"token-{account_id}",
        seats=3,
    )


@pytest_asyncio.fixture
async def two(tmp_path):
    upstream = FakeUpstream()
    await upstream.start()
    settings = Settings(
        upstream_origin=upstream.origin,
        proxy=None,
        cookies={},
        user_agent="MirrorTest/template",
        originator="chatgpt.com",
        access_token="",
        plan_type="plus",
        sandbox_origin=upstream.origin,
        state_dir=str(tmp_path),
        control_origin="http://carpool.invalid",
        control_key=KEY,
    )
    pool = Pool(settings, StaticAccounts([
        _account(ACCOUNT, OUR_COOKIE, "MirrorTest/account-A"),
        _account(OTHER, "another-accounts-session", "MirrorTest/account-B"),
    ]))
    pool._sync = None  # Static transport fixture: no business authority.
    app = create_app(pool)
    app.state.event_reporter.settings = replace(settings, control_origin='')
    async with _serve(app) as (base, port):
        yield base, pool, upstream
    await pool.aclose()
    await upstream.stop()


async def test_探活回答页面_API_和出口三件事(two):
    base, _, upstream = two
    async with _client() as client:
        got = await client.post(f"{base}/internal/probe",
                                json={"account_id": ACCOUNT},
                                headers={"x-mirror-internal-key": KEY})
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["page"] == 200
    assert body["signed_in"] is True, "页面上有 email/planType，就应当判成登录态"
    assert body["api"] == 200
    assert body["exit_ip"] == "203.0.113.7"
    assert body["error"] == ""


async def test_探活走的是这个号自己的凭据和_UA(two):
    """两个号各有各的 cookie 罐；拿错一个，另一个号上就会「有时掉登录」。"""
    base, _, upstream = two
    async with _client() as client:
        got = await client.post(f"{base}/internal/probe",
                                json={"account_id": OTHER},
                                headers={"x-mirror-internal-key": KEY})
    assert got.status_code == 200
    assert got.json()["account_id"] == OTHER

    seen = [row for row in upstream.seen if row.target in ("/", "/backend-api/me")]
    assert seen, "上游一次都没被问过"
    for row in seen:
        expected = "another-accounts-session" if row.target == "/" else "fresh"
        assert expected in row.headers.get("cookie", "")
        assert row.headers.get("user-agent") == "MirrorTest/account-B"


async def test_页面匿名但_API_还活着_两件事要分开报(two):
    """这正是「软限流」和「会话死了」的分界。合成一个布尔值的话，
    软限流的号会被当成死号停掉——而它过一会儿自己就好了。"""
    base, _, upstream = two
    upstream.pages["/"] = ("text/html; charset=utf-8", ANON_PAGE)
    async with _client() as client:
        body = (await client.post(f"{base}/internal/probe",
                                  json={"account_id": ACCOUNT},
                                  headers={"x-mirror-internal-key": KEY})).json()
    assert body["page"] == 200
    assert body["signed_in"] is False
    assert body["api"] == 200, "API 这一发没被降级"


async def test_没有密钥就探不了_而且不碰上游(two):
    base, _, upstream = two
    before = len(upstream.seen)
    async with _client() as client:
        wrong = await client.post(f"{base}/internal/probe",
                                  json={"account_id": ACCOUNT},
                                  headers={"x-mirror-internal-key": "nope"})
        missing = await client.post(f"{base}/internal/probe",
                                    json={"account_id": ACCOUNT})
    assert wrong.status_code == 403
    assert missing.status_code == 403
    assert len(upstream.seen) == before, "被拒的探活不该出网"


async def test_不在池子里的号答_absent(two):
    base, _, upstream = two
    before = len(upstream.seen)
    async with _client() as client:
        body = (await client.post(f"{base}/internal/probe",
                                  json={"account_id": "nobody"},
                                  headers={"x-mirror-internal-key": KEY})).json()
    assert body == {"account_id": "nobody", "state": "absent"}
    assert len(upstream.seen) == before


async def test_传输层失败是一个结论_不是异常(two):
    """出口坏了的时候，端点要回答「我没问成」，而不是 500。"""
    base, pool, upstream = two
    await upstream.stop()            # 上游整个不在了
    async with _client() as client:
        got = await client.post(f"{base}/internal/probe",
                                json={"account_id": ACCOUNT},
                                headers={"x-mirror-internal-key": KEY})
    assert got.status_code == 200
    body = got.json()
    assert body["page"] == 0 and body["error"], body


@pytest.mark.parametrize('plan,verified',[('plus',True),('pro',True),('free',False),('guest',False)])
async def test_probe_requires_actual_identity_and_paid_plan(monkeypatch,plan,verified):
    from types import SimpleNamespace

    from curl_cffi.requests import Headers
    from mirror.upstream import Gate
    gate=Gate(Settings(upstream_origin='https://chatgpt.com',proxy=None,cookies={},user_agent='fixture',originator='',account_id='account-1'))
    async def response(url,**kwargs):
        if url.endswith('/me'):
            body={'id':'user-1','account_id':'account-1','email':'private@example.test'}
        elif '/accounts/check/' in url:
            body={'accounts':{'account-1':{'account':{'plan_type':plan}}}}
        else: body={}
        return SimpleNamespace(status_code=200,headers=Headers(),text='ip=192.0.2.1\n',content=b'',json=lambda:body)
    monkeypatch.setattr(gate._session,'get',response)
    try:
        result=await gate.probe()
        assert result['identity_verified'] is verified and result['plan_type']==plan
        assert result['identity_state'] == 'verified'
        assert result['tier_state'] == ('verified' if verified else 'not_paid')
        assert 'private@example.test' not in str(result)
    finally: await gate.aclose()


async def test_probe_missing_account_is_not_proof_of_dead_session(monkeypatch):
    from types import SimpleNamespace

    from curl_cffi.requests import Headers
    from mirror.upstream import Gate
    gate = Gate(Settings(upstream_origin='https://chatgpt.com', proxy=None, cookies={},
                         user_agent='fixture', originator='', account_id='local-1'))
    async def response(url, **kwargs):
        body = {'id': 'user-fixture', 'email': 'private@example.test'} if url.endswith('/me') else {}
        if '/accounts/check/' in url:
            body = {'accounts': {'different-upstream-id': {'account': {'plan_type': 'plus'}}}}
        return SimpleNamespace(status_code=200, headers=Headers(), text='', content=b'', json=lambda: body)
    monkeypatch.setattr(gate._session, 'get', response)
    try:
        result = await gate.probe()
        assert result['identity_state'] == 'verified'
        assert result['tier_state'] == 'account_missing'
        assert result['identity_verified'] is False
        assert 'different-upstream-id' not in str(result)
        assert 'private@example.test' not in str(result)
    finally:
        await gate.aclose()


# ---------------------------------------------------------------- helpers


class _Client:
    """A plain client: these tests are server-to-server, no seat pass."""

    def __init__(self, base: str) -> None:
        self.base = base
        self._session = None

    async def __aenter__(self):
        from curl_cffi.requests import AsyncSession
        self._session = AsyncSession()
        return self

    async def __aexit__(self, *exc):
        await self._session.close()

    async def post(self, url: str, **kwargs):
        return await self._session.post(url, **kwargs)


def _client() -> _Client:
    return _Client("")


@pytest.mark.parametrize("failure", [429, 503, "timeout"])
async def test_plan_probe_retains_transient_failure(monkeypatch, failure):
    from types import SimpleNamespace

    from curl_cffi.requests import Headers
    from mirror.upstream import Gate
    gate = Gate(Settings(upstream_origin="https://chatgpt.com", proxy=None, cookies={},
                         user_agent="fixture", originator="", account_id="account-1"))
    async def response(url, **kwargs):
        status, body = 200, {}
        if url.endswith("/me"):
            body = {"id": "user-1", "account_id": "account-1", "email": "example@example.test"}
        if "/accounts/check/" in url:
            if failure == "timeout": raise TimeoutError()
            status = failure
        return SimpleNamespace(status_code=status, headers=Headers(), text="", content=b"", json=lambda: body)
    monkeypatch.setattr(gate._session, "get", response)
    try:
        result = await gate.probe()
        assert result["identity_verified"] is False
        assert result["plan_error"]
        assert result.get("plan_status", 0) == (0 if failure == "timeout" else failure)
    finally:
        await gate.aclose()


async def test_probe_uses_fresh_bearer_for_identity_not_guest_cookie_response(monkeypatch):
    from types import SimpleNamespace

    from curl_cffi.requests import Headers
    from mirror.upstream import Gate
    gate=Gate(Settings(upstream_origin='https://chatgpt.com',proxy=None,cookies={},
                       user_agent='fixture',originator='',account_id='account-1'))
    calls=[]
    async def token():return 'synthetic-current-bearer'
    async def response(url,**kwargs):
        calls.append(url)
        authenticated=kwargs.get('headers',{}).get('Authorization')=='Bearer synthetic-current-bearer'
        if url.endswith('/me'):
            body={'id':'user-1','email':'example@example.test'} if authenticated else {'id':'ua-guest'}
        elif '/accounts/check/' in url:
            body={'accounts':{'account-1':{'account':{'plan_type':'pro'}}}} if authenticated else {'accounts':{}}
        else:body={}
        return SimpleNamespace(status_code=200,headers=Headers(),text='',content=b'',json=lambda:body)
    monkeypatch.setattr(gate,'access_token',token)
    monkeypatch.setattr(gate._session,'get',response)
    try:
        result=await gate.probe()
        assert result['identity_verified'] is True
        assert result['plan_type']=='pro'
        assert sum(u.endswith('/me') for u in calls)==1
        assert sum('/accounts/check/' in u for u in calls)==1
        assert 'synthetic-current-bearer' not in str(result)
    finally:await gate.aclose()


async def test_probe_deadline_returns_partial_observation_and_stage(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from curl_cffi.requests import Headers

    from mirror import upstream
    gate = upstream.Gate(Settings(upstream_origin='https://chatgpt.com', proxy=None,
        cookies={}, user_agent='fixture', originator='', account_id='account-1'))
    monkeypatch.setattr(upstream, 'PROBE_TIMEOUT_SECONDS', 0.02, raising=False)
    cancelled = asyncio.Event()
    async def response(url, **kwargs):
        if url.endswith('/me'):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return SimpleNamespace(status_code=200, headers=Headers(), text='', content=b'', json=lambda: {})
    async def token(): return 'synthetic-current-bearer'
    monkeypatch.setattr(gate, 'access_token', token)
    monkeypatch.setattr(gate._session, 'get', response)
    try:
        result = await asyncio.wait_for(gate.probe(), 0.2)
        assert result['page'] == 200
        assert result['probe_timeout'] is True
        assert result['probe_stage'] == 'identity'
        assert result['identity_verified'] is False
        assert cancelled.is_set()
        assert 'synthetic-current-bearer' not in str(result)
    finally:
        await gate.aclose()


async def test_probe_bootstrap_deadline_is_distinct_from_dead_session(two, monkeypatch):
    import asyncio

    from mirror import app as app_module
    base, pool, _ = two
    monkeypatch.setattr(app_module, 'PROBE_BOOTSTRAP_SECONDS', 0.02, raising=False)
    async def unavailable(account_id):
        await asyncio.Event().wait()
    monkeypatch.setattr(pool, 'worker', unavailable)
    async with _client() as client:
        response = await asyncio.wait_for(client.post(f'{base}/internal/probe',
            json={'account_id': ACCOUNT}, headers={'x-mirror-internal-key': KEY}), 0.2)
    assert response.status_code == 200
    assert response.json()['probe_stage'] == 'bootstrap'
    assert response.json()['probe_timeout'] is True
