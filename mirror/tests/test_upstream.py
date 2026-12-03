"""令牌：什么时候可以盖在请求上。

**过期的令牌比没有更糟。** 实测（2026-10-15，一个从老号池导进来的 Pro 号）：
`/api/auth/session` 刷回来的令牌 `exp` 是一周前，把它盖在请求上，上游答
`401 token_revoked`——**同一个请求，只带 cookie 就是 200**。所以一个过期令牌
会让整页都坏掉，包括那些根本不需要 bearer 的部分。

**这些测试一律打假上游。** 第一版打的是真 chatgpt.com，于是四条测试跑 75 秒
（每条都在等一个注定失败的刷新超时），而整个变异套件从 33 秒涨到 109 秒。
单元测试不该碰互联网——那既慢又不确定。
"""
from __future__ import annotations

import base64
import json
import time

import pytest_asyncio
from curl_cffi.requests import AsyncSession

from mirror import seats
from mirror.app import create_app
from mirror.config import Settings
from mirror.pool import Pool
from mirror.upstream import Gate
from tests.conftest import ACCOUNT, _serve, as_seat, make_pool
from tests.fake_upstream import OUR_COOKIE, FakeUpstream


def _jwt(exp: float) -> str:
    """一个 shaped-like-a-JWT 的令牌。签名不验，`_exp_of` 只读载荷。"""
    def part(payload: dict) -> str:
        raw = json.dumps(payload).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return f"{part({'alg': 'none'})}.{part({'exp': exp})}.signature"


@pytest_asyncio.fixture
async def upstream():
    fake = FakeUpstream()
    await fake.start()
    yield fake
    await fake.stop()


def _gate(token: str, origin: str) -> Gate:
    return Gate(Settings(upstream_origin=origin, proxy=None,
                         cookies={"__Secure-next-auth.session-token": OUR_COOKIE},
                         user_agent="T", originator="chatgpt.com",
                         access_token=token))


async def _asks_for_a_session(upstream) -> int:
    return sum(1 for seen in upstream.seen if seen.target.startswith("/api/auth/session"))


async def test_一个还在有效期内的令牌直接用_不再去刷(upstream):
    """别把这条规则做过头：好令牌要用，否则每个请求都白跑一次上游。"""
    token = _jwt(time.time() + 3600)
    gate = _gate(token, upstream.origin)
    assert await gate.access_token() == token
    assert await _asks_for_a_session(upstream) == 0, "好令牌还去刷新了"
    await gate.aclose()


async def test_读不出过期时间的令牌当成能用(upstream):
    """拿不到 `exp` 就不刷新、也不丢——它多半还能用，而丢掉的代价是每请求一刷。"""
    gate = _gate("not-a-jwt", upstream.origin)
    assert await gate.access_token() == "not-a-jwt"
    await gate.aclose()


async def test_过期的令牌会被换成刷新回来的那一个(upstream):
    """存着的是过期的，刷新能拿到好的——用好的那个，而不是把过期的盖上去。"""
    upstream.pages["/api/auth/session"] = (
        "application/json",
        json.dumps({"accessToken": _jwt(time.time() + 3600)}).encode())
    gate = _gate(_jwt(time.time() - 86400), upstream.origin)
    token = await gate.access_token()
    assert token and token != "", "没拿到令牌"
    assert await _asks_for_a_session(upstream) == 1
    await gate.aclose()


async def test_刷新刷回一个过期令牌时就不带令牌(upstream):
    """**这正是真机上发生的事。**

    池子里那个号的 `access_token` 是空的，镜像去刷新，刷回来一个过期的，
    然后把它盖在每一个请求上——于是整页都坏掉。

    刷新刷不出可用的东西时，正确的动作是**不带令牌继续**：cookie 本身还能认
    （实测 200），而不带令牌最坏也只是少了一层。
    """
    upstream.pages["/api/auth/session"] = (
        "application/json",
        json.dumps({"accessToken": _jwt(time.time() - 86400)}).encode())
    gate = _gate("", upstream.origin)
    assert await gate.access_token() == "", "刷回来的过期令牌被采用了"
    # 认出来了就别每请求再刷一次：那是一次白跑的上游调用。
    assert gate._next_try > time.time()
    await gate.aclose()


async def test_认自己要把会话交换里的_cookie_收下再换一次(upstream):
    """**冷启动的形状。** 采来的令牌过期了，第一发 `/api/auth/session` 换不出来
    （上游回空的 accessToken），**而这一发的 Set-Cookie 是新的**——真实上游就是
    这么把旧会话换掉的。这条路径是直连的（不走 `open`），所以以前只有被代理的
    响应才教给 jar，这些 cookie 被丢掉了；后果要用分钟计：得等那份文档把 cookie
    教会 jar，60 秒后的下一发才换得出令牌。

    所以 `prime` 做两件事：把这一发收下，再换一次。
    """
    upstream.cold_session = True
    gate = _gate(_jwt(time.time() - 3600), upstream.origin)   # 采来的已经过期

    assert await gate.access_token() == "", "第一次就换出来了，这个形状没被复现"
    # 这一发换不出令牌，但它的 cookie 必须收下——收下了下一次才有东西可用。
    assert "fresh" in gate.jar.header(), "会话交换里的 cookie 被丢掉了"
    await gate.prime()

    assert await gate.access_token(), "认完了还是换不出令牌"
    await gate.aclose()


async def test_建好一个号的第一件事是把自己认出来(upstream):
    """**部署/重启之后第一位乘客看到的那一页。**

    实测（2026-10-16，连续两次都在部署重启后的第一轮）：进聊天页进去了，侧栏在、
    会话列表也在，**输入框永远挂不起来**，而客户端不报错。服务侧那一份文档是
    降级的一份（678 KB 对 613 KB，`prompt-textarea` 不在里面），成因是第一个请求
    **不带令牌**问的上游。所以建号之后先认完自己，再让任何人用它——第一位乘客
    不该承担这一跳。
    """
    upstream.cold_session = True
    settings = Settings(upstream_origin=upstream.origin, proxy=None,
                        cookies={"__Secure-next-auth.session-token": OUR_COOKIE},
                        user_agent="T", originator="chatgpt.com",
                        access_token=_jwt(time.time() - 3600),
                        account_id=ACCOUNT, plan_type="free",
                        sandbox_origin=upstream.origin)
    pool = make_pool(settings)
    async with _serve(create_app(pool)) as (base, _):
        async with AsyncSession(headers=as_seat(seats.OWNER)) as client:
            assert (await client.get(f"{base}/")).status_code == 200
    await pool.aclose()

    docs = [seen for seen in upstream.seen if seen.target == "/"]
    assert docs, "文档没到上游"
    assert any("authorization" in {k.lower() for k in seen.headers} for seen in docs), \
        "文档是不带令牌问上游的——上游会给一份输入框挂不起来的降级页"
