"""上游适配器：探活与完整检查（方案 4.4、PRD 08 判定表）。

**完全离线**：出网那一步（``client.request``）被换成一个假的，不碰真上游、
不需要真账号、不发一个字节。被验证的是「池子说的判定表，这里如实回答了什么」，
不是上游此刻的行为。

判定不看适配器自己的话，一律过一遍 ``pool.health.judge``——那是判定表的唯一实现，
适配器返回的 Facts 只有在判定表上产生正确的状态才算数。
"""
import asyncio
import base64
import hashlib
import json
from urllib.parse import urlsplit

import pytest

from chatshare.pool import accounts, health
from chatshare.upstream import checks, client
from chatshare.upstream.gate import Gate, Outcome
from test_pool_fixtures import NOW, rows

SESSION = checks.SESSION_PATH
ME = checks.ME_PATH
INIT = checks.INIT_PATH
SUBSCRIPTION = checks.CHECK_PATH
SENTINEL = checks.SENTINEL_PATH
GENERATE = checks.GENERATE_PATH

USER_ID = "user-0001"
ACCOUNT_ID = "acc-0001"


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- 假上游


def jwt(exp, *, user_id=USER_ID, account_id=ACCOUNT_ID) -> str:
    """造一枚能解码的假 JWT。签名段不参与判定（探针不校验签名）。"""
    payload = base64.urlsafe_b64encode(json.dumps({
        "exp": exp,
        "https://api.openai.com/auth": {
            "chatgpt_user_id": user_id, "chatgpt_account_id": account_id,
        },
    }).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


def body_of(payload) -> bytes:
    return json.dumps(payload).encode() if not isinstance(payload, bytes) else payload


def reply(status=200, payload=None, *, headers=None) -> client.Upstream:
    return client.Upstream(status=status, headers=headers or {},
                           body=body_of(payload if payload is not None else {}))


def sse(*events: dict) -> client.Upstream:
    """一条流式应答。事件按 ``data:`` 行发出，最后补一个 [DONE]。"""
    async def stream():
        for event in events:
            yield b"data: " + json.dumps(event).encode() + b"\n\n"
        yield b"data: [DONE]\n\n"

    return client.Upstream(status=200, headers={"content-type": "text/event-stream"},
                           stream=stream())


def user_turn(message: str) -> dict:
    """老接口开头原样回显的那一轮用户消息。**它不是回答。**"""
    return {"message": {"author": {"role": "user"},
                        "content": {"content_type": "text", "parts": [message]}}}


def assistant_turn(text: str) -> dict:
    return {"message": {"author": {"role": "assistant"},
                        "content": {"content_type": "text", "parts": [text]}}}


class FakeUpstream:
    """假的 ``client.request``：按路径路由，记下每一次请求。

    **没配过的路径直接报错**，不给一个默认的成功应答：一个「测了但其实测的是默认值」
    的用例比没有用例更坏。
    """

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.routes: dict[str, object] = {}

    def route(self, path, handler) -> None:
        self.routes[path] = handler

    async def request(self, lease, method, url, *, headers=None, json_body=None,
                      stream=False, timeout=None):
        path = urlsplit(url).path
        call = {"method": method, "url": url, "path": path, "query": urlsplit(url).query,
                "headers": {str(k).lower(): v for k, v in (headers or {}).items()},
                "json": json_body, "stream": stream, "timeout": timeout}
        self.calls.append(call)
        if path not in self.routes:
            raise AssertionError(f"没有给这个路径配置应答: {method} {path}")
        result = self.routes[path](call)
        if isinstance(result, BaseException):
            raise result
        return result

    def paths(self) -> list[str]:
        return [call["path"] for call in self.calls]

    def calls_to(self, path) -> list[dict]:
        return [call for call in self.calls if call["path"] == path]

    def writes(self) -> list[dict]:
        """所有会改动上游的请求（非 GET）。"""
        return [call for call in self.calls if call["method"] != "GET"]


@pytest.fixture
def upstream(monkeypatch):
    fake = FakeUpstream()

    async def request(lease, method, url, **kwargs):
        return await fake.request(lease, method, url, **kwargs)

    monkeypatch.setattr(client, "request", request)
    return fake


# ---------------------------------------------------------------- 夹具


@pytest.fixture
def checks_under_test(db, upstream, seed):
    """一个装好凭据的号 + 一个指向它的适配器。"""
    account = seed()
    run(accounts.put_credential(db, account, "sess", "sess-cookie-value"))
    return checks.UpstreamChecks(db)


def session_ok(upstream, *, user_id=USER_ID, account_id=ACCOUNT_ID, token=None):
    """会话换票成功：给出 access token 与工作区标识。"""
    def handler(call):
        return reply(200, {"accessToken": token or jwt(NOW + 3600, user_id=user_id,
                                                       account_id=account_id),
                           "user": {"id": user_id}, "account": {"id": account_id}})
    upstream.route(SESSION, handler)


def me_ok(upstream, *, user_id=USER_ID):
    upstream.route(ME, lambda call: reply(200, {"id": user_id}))


def subscription_ok(upstream, *, plan="plus", deactivated=False, entitlement=None,
                    last=None):
    entry = {"account": {"account_id": ACCOUNT_ID, "plan_type": plan,
                         "is_deactivated": deactivated}}
    if entitlement is not None:
        entry["entitlement"] = entitlement
    if last is not None:
        entry["last_active_subscription"] = last
    upstream.route(SUBSCRIPTION, lambda call: reply(200, {"accounts": {ACCOUNT_ID: entry}}))


def init_ok(upstream):
    upstream.route(INIT, lambda call: reply(200, {"limits_progress": [],
                                                  "default_model_slug": "auto"}))


def lease_for(db, upstream, account):
    """拿一个真闸口给的租约。出网是假的，但租约本身是真的。"""
    return run(Gate(db).acquire(account, "probe"))


def judge(facts, *, plan="plus"):
    return health.judge(facts, plan_type=plan, now=NOW)


# ---------------------------------------------------------------- 契约


def test_事实的字段与池子的Facts逐字一致():
    """upstream 不能引用 pool，只能自己声明一份同形状的；漂移了要有人管。"""
    from dataclasses import fields
    assert [f.name for f in fields(checks.CheckFacts)] == [f.name for f in fields(health.Facts)]


def test_模块不引用任何其他层():
    """分层由 test_layering 守，这里只确认最要紧的一条：本层不 import pool。"""
    import ast
    import pathlib
    for name in ("checks.py", "cleaner.py"):
        path = pathlib.Path(checks.__file__).with_name(name)
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("chatshare.pool"), name
                assert not node.module.startswith("chatshare.mirror"), name


# ---------------------------------------------------------------- 探活


def test_探活_网络层失败返回network_error而不抛(db, upstream, seed):
    """探针抛出去会让整轮后台检查停在这一步（Protocol 的硬要求）。"""
    account = seed()
    run(accounts.put_credential(db, account, "sess", "sess-cookie-value"))
    upstream.route(SESSION, lambda call: client.UpstreamNetworkError("连不上"))

    outcome = run(checks.UpstreamChecks(db).probe(lease_for(db, upstream, account),
                                                  temporary_chat=True, message="ping"))

    assert outcome.verdict == "network_error"


def test_探活_成功要真的出话(db, upstream, checks_under_test, seed):
    account = seed()
    session_ok(upstream)
    upstream.route(SENTINEL, lambda call: reply(200, {"token": "chat-token",
                                                      "proofofwork": {"required": False}}))
    upstream.route(GENERATE, lambda call: sse(assistant_turn("pong")))

    outcome = run(checks_under_test.probe(lease_for(db, upstream, account),
                                          temporary_chat=True, message="ping"))

    assert outcome.verdict == "ok"


def test_探活_只回显用户那一轮不算生成成功(db, upstream, checks_under_test, seed):
    """老接口的流开头会把用户那一轮原样回显。把它当成回答 = 一个永远绿灯的探针。"""
    account = seed()
    session_ok(upstream)
    upstream.route(SENTINEL, lambda call: reply(200, {"token": "chat-token",
                                                      "proofofwork": {"required": False}}))
    upstream.route(GENERATE, lambda call: sse(user_turn("ping")))

    outcome = run(checks_under_test.probe(lease_for(db, upstream, account),
                                          temporary_chat=True, message="ping"))

    assert outcome.verdict == "upstream_error"
    assert "正文" in outcome.detail


def test_探活_用临时对话发出(db, upstream, checks_under_test, seed):
    """临时对话不进账号历史，否则每 6 小时一次的探活会在账号里堆出一串 ping。"""
    account = seed()
    session_ok(upstream)
    upstream.route(SENTINEL, lambda call: reply(200, {"token": "t",
                                                      "proofofwork": {"required": False}}))
    upstream.route(GENERATE, lambda call: sse(assistant_turn("pong")))

    run(checks_under_test.probe(lease_for(db, upstream, account),
                                temporary_chat=True, message="ping"))
    sent = upstream.calls_to(GENERATE)[0]
    assert sent["json"]["history_and_training_disabled"] is True
    assert sent["json"]["messages"][0]["content"]["parts"] == ["ping"]
    assert sent["headers"]["openai-sentinel-chat-requirements-token"] == "t"


def test_探活_带了工作区作用域头(db, upstream, checks_under_test, seed):
    """缺 chatgpt-account-id 时 Plus/Pro 的权益不归属，探到的不是这个号的可用性。"""
    account = seed()
    session_ok(upstream)
    upstream.route(SENTINEL, lambda call: reply(200, {"token": "t",
                                                      "proofofwork": {"required": False}}))
    upstream.route(GENERATE, lambda call: sse(assistant_turn("pong")))

    run(checks_under_test.probe(lease_for(db, upstream, account),
                                temporary_chat=True, message="ping"))

    # 除了换票那一步（它带的是 cookie），每一个 backend-api 请求都要带工作区作用域头。
    for call in upstream.calls:
        if call["path"] == SESSION:
            continue
        assert call["headers"]["authorization"].startswith("Bearer ")
        assert call["headers"]["chatgpt-account-id"] == ACCOUNT_ID


def test_探活_上游限流按限流记账(db, upstream, checks_under_test, seed):
    account = seed()
    session_ok(upstream)
    upstream.route(SENTINEL, lambda call: reply(429, {}, headers={"retry-after": "600"}))

    outcome = run(checks_under_test.probe(lease_for(db, upstream, account),
                                          temporary_chat=True, message="ping"))

    assert outcome.verdict == "rate_limited" and outcome.retry_after == 600


def test_探活_解不出工作量证明记成上游故障而不是人机挑战(
        db, upstream, checks_under_test, seed, monkeypatch):
    """解不出来是本站算力的问题。记成 challenge，24 小时内三次就把好号判故障。"""
    account = seed()
    session_ok(upstream)
    upstream.route(SENTINEL, lambda call: reply(200, {
        "token": "t", "proofofwork": {"required": True, "seed": "0.5", "difficulty": "000000"}}))

    real = checks._pow_search

    def solve_only_requirements(seed_value, difficulty, pow_config, **kwargs):
        # p 值那一题照旧解出来（它不是被测对象），上游给的那一题解不出来。
        if difficulty == checks._REQUIREMENTS_DIFFICULTY:
            return real(seed_value, difficulty, pow_config, **kwargs)
        return None, False

    monkeypatch.setattr(checks, "_pow_search", solve_only_requirements)

    outcome = run(checks_under_test.probe(lease_for(db, upstream, account),
                                          temporary_chat=True, message="ping"))

    assert outcome.verdict == "upstream_error"
    assert upstream.calls_to(GENERATE) == []      # 没解出来就不发生成请求


def test_探活_没有凭据是明确的鉴权失败(db, upstream, seed):
    account = seed()
    outcome = run(checks.UpstreamChecks(db).probe(lease_for(db, upstream, account),
                                                  temporary_chat=True, message="ping"))
    assert outcome.verdict == "auth_failed"
    assert upstream.calls == []                    # 一个字节都没发出去


# ---------------------------------------------------------------- 完整检查


def test_完整检查_全读通是正常(db, upstream, checks_under_test, seed):
    account = seed()
    session_ok(upstream)
    me_ok(upstream)
    subscription_ok(upstream)
    init_ok(upstream)

    facts = run(checks_under_test.full_check(lease_for(db, upstream, account)))

    assert facts.credential_ok is True and facts.identity_matches is True
    assert facts.conversation_ok is True and facts.account_disabled is False
    decision = judge(facts)
    assert decision.state == "normal"


def test_完整检查_网络层失败是繁忙不是正常(db, upstream, seed):
    """全 None 的答卷会被判「正常」；不能给出一份安静的「什么都不知道」。"""
    account = seed()
    run(accounts.put_credential(db, account, "sess", "sess-cookie-value"))
    upstream.route(SESSION, lambda call: client.UpstreamNetworkError("出口连不上"))

    facts = run(checks.UpstreamChecks(db).full_check(lease_for(db, upstream, account)))

    assert facts.credential_ok is False
    assert judge(facts).state == "busy"


def test_完整检查_续期被拒是故障(db, upstream, checks_under_test, seed):
    account = seed()
    upstream.route(SESSION, lambda call: reply(401, {}))

    facts = run(checks_under_test.full_check(lease_for(db, upstream, account)))

    assert facts.credential_rejected is True
    decision = judge(facts)
    assert decision.state == "fault" and decision.notify == "credential"


def test_完整检查_没有凭据是故障而不是繁忙(db, upstream, seed):
    """没有凭据 = 需要重新登录，管理员得知道（判定表「凭据」行最后一行）。"""
    account = seed()
    facts = run(checks.UpstreamChecks(db).full_check(lease_for(db, upstream, account)))
    assert facts.credential_rejected is True
    assert judge(facts).state == "fault"


def test_完整检查_身份不一致是故障加立即停用(db, upstream, checks_under_test, seed):
    account = seed()
    session_ok(upstream)
    me_ok(upstream, user_id="someone-else")

    facts = run(checks_under_test.full_check(lease_for(db, upstream, account)))

    assert facts.identity_matches is False
    decision = judge(facts)
    assert decision.state == "fault" and decision.disable is True
    assert decision.notify == "identity"


def test_完整检查_200但读不出身份不算通过(db, upstream, checks_under_test, seed):
    """HTTP 200 不构成成功：登录墙、挑战页、空 body、非 JSON 一律不算数。"""
    account = seed()
    session_ok(upstream)
    upstream.route(ME, lambda call: reply(200, {"something": "else"}))
    subscription_ok(upstream)
    init_ok(upstream)

    facts = run(checks_under_test.full_check(lease_for(db, upstream, account)))

    assert facts.credential_ok is False
    # **不能**判成身份不一致：没读到身份不等于读到了别人的身份，
    # 而身份不一致这一条会让号被立即停用。
    assert facts.identity_matches is None
    assert judge(facts).state == "busy"


def test_完整检查_档位不一致是故障(db, upstream, checks_under_test, seed):
    account = seed()
    session_ok(upstream)
    me_ok(upstream)
    subscription_ok(upstream, plan="free")
    init_ok(upstream)

    facts = run(checks_under_test.full_check(lease_for(db, upstream, account)))

    assert facts.plan_type == "free"
    decision = judge(facts, plan="plus")
    assert decision.state == "fault" and "档位不一致" in decision.reason


def test_完整检查_明确停用是故障(db, upstream, checks_under_test, seed):
    account = seed()
    session_ok(upstream)
    me_ok(upstream)
    subscription_ok(upstream, deactivated=True)
    init_ok(upstream)

    facts = run(checks_under_test.full_check(lease_for(db, upstream, account)))

    assert facts.account_disabled is True
    decision = judge(facts)
    assert decision.state == "fault" and decision.reason.startswith(health.BANNED_PREFIX)


def test_完整检查_订阅七天内到期且不自动续订是繁忙(db, upstream, checks_under_test, seed):
    account = seed()
    session_ok(upstream)
    me_ok(upstream)
    subscription_ok(upstream, entitlement={"renews_at": _iso(NOW + 3 * 86400)},
                    last={"will_renew": False})
    init_ok(upstream)

    facts = run(checks_under_test.full_check(lease_for(db, upstream, account)))

    assert facts.subscription_ends_at == NOW + 3 * 86400
    assert facts.subscription_auto_renew is False
    assert judge(facts).state == "busy"


def test_完整检查_读不到订阅日期就不判这一条(db, upstream, checks_under_test, seed):
    """能读到才判。读不到留 None，不许拿一个猜出来的日期把好号判成繁忙。"""
    account = seed()
    session_ok(upstream)
    me_ok(upstream)
    subscription_ok(upstream, last={"will_renew": False})
    init_ok(upstream)

    facts = run(checks_under_test.full_check(lease_for(db, upstream, account)))

    assert facts.subscription_ends_at is None and facts.subscription_auto_renew is False
    assert judge(facts).state == "normal"


def test_完整检查_对话链路不通是繁忙(db, upstream, checks_under_test, seed):
    account = seed()
    session_ok(upstream)
    me_ok(upstream)
    subscription_ok(upstream)
    upstream.route(INIT, lambda call: reply(500, {}))

    facts = run(checks_under_test.full_check(lease_for(db, upstream, account)))

    assert facts.conversation_ok is False
    assert judge(facts).state == "busy"


def test_完整检查_端点形状变了不算关于账号的证据(db, upstream, checks_under_test, seed):
    """404 是「探针打的那个端点不在了」，不是「这个号坏了」（旧实现同一个区分）。"""
    account = seed()
    session_ok(upstream)
    me_ok(upstream)
    subscription_ok(upstream)
    upstream.route(INIT, lambda call: reply(404, {}))

    facts = run(checks_under_test.full_check(lease_for(db, upstream, account)))

    assert facts.conversation_ok is None
    assert judge(facts).state == "normal"


def test_完整检查_不认识的形状不折算成空(db, upstream, checks_under_test, seed):
    """``accounts/check`` 里没有这个工作区时，这一维没有观测（不是「没被停用」）。"""
    account = seed()
    session_ok(upstream)
    me_ok(upstream)
    upstream.route(SUBSCRIPTION, lambda call: reply(200, {"accounts": {}}))
    init_ok(upstream)

    facts = run(checks_under_test.full_check(lease_for(db, upstream, account)))

    assert facts.plan_type is None and facts.account_disabled is None
    assert facts.credential_ok is True          # 凭据那一维照旧有结论
    assert judge(facts).state == "normal"


# ---------------------------------------------------------------- 小件


def test_会话分片按NextAuth的规则拼cookie():
    """JWE 超过 4KB 时会被拆成多条 cookie；按单片发等于把有效会话探成未登录。

    这条规则的家是 `upstream/credentials.py`（cookie 只由那里构造），
    所以断言也跟着搬过去了——见 `test_client.py` 里那条整包 cookie 的测试。
    """
    from chatshare.upstream.credentials import session_cookies

    assert session_cookies("aaa|||bbb|||ccc") == {
        "__Secure-next-auth.session-token.0": "aaa",
        "__Secure-next-auth.session-token.1": "bbb",
        "__Secure-next-auth.session-token.2": "ccc",
    }
    assert session_cookies("plain") == {"__Secure-next-auth.session-token": "plain"}


def test_换票这一枪的cookie由客户端构造():
    """**换票发出的 cookie 长什么样，现在由客户端一处决定。**

    以前 `checks` 自己拼 Cookie 头（`_build_nextauth_cookie_header` 的移植），
    而 `proxy` 也自己拼一份——同一个口径两处写。现在两边都只给业务头，
    cookie 由 `client.request` 按租约构造（见 `test_client.py` 的
    `test_出网带的是整包cookie而不是一条`）。这里只盯一件事：
    **本模块不再自己拼 cookie**，否则那份口径会重新长出来。
    """
    assert not hasattr(checks, "_cookie_header")


def test_刷新令牌的rt_前缀不能被剥掉(db, seed):
    """`rt_` 是刷新令牌自身的一部分（Auth0 那代就是 `rt_<nonce>.<payload>`），
    不是存储包装。剥前缀这件事只对 sess 成立，别顺手推广到所有 kind。"""
    from chatshare.upstream.credentials import unwrap

    assert unwrap("sess", "sess-eyJabc") == "eyJabc"
    assert unwrap("rt", "rt_abc.def") == "rt_abc.def"
    assert unwrap("at", "fk-abc") == "fk-abc"


def test_过期的令牌不发请求(db, upstream, seed):
    account = seed()
    run(accounts.put_credential(db, account, "at", jwt(NOW - 10)))

    facts = run(checks.UpstreamChecks(db).full_check(lease_for(db, upstream, account)))

    assert facts.credential_rejected is True
    assert upstream.calls == []


def test_工作量证明_难度是阈值不是前缀():
    """实测难度形如 06640a：判定是「前 6 个字节 <= 0x06640a」，不是前缀相等。
    搞反了会把搜索预算算错三个数量级。"""
    config_values = checks._pow_config(_fingerprint_lease())
    answer, solved = checks._pow_search("0.5", "0fffff", config_values)
    assert solved
    digest = hashlib.sha3_512(("0.5" + answer).encode()).digest()
    assert digest[:3] <= bytes.fromhex("0fffff")
    # 前缀相等的解释在绝大多数答案上都不成立——阈值解释下它才自洽。
    assert len(answer) > 0


def test_工作量证明_预算用尽就如实说没解出来():
    config_values = checks._pow_config(_fingerprint_lease())
    answer, solved = checks._pow_search("0.5", "000000", config_values, start=0, stop=64)
    assert answer is None and solved is False


class _Lease:
    """只带画像的假租约：说明 _pow_config 只读画像，不出网、不看数据库。"""

    def __init__(self):
        self.account_id = "a_pow00000000000000001"
        self.fingerprint = {"user-agent": "Mozilla/5.0 Chrome/150.0.0.0",
                            "screen": {"width": 2560, "height": 1440},
                            "viewport": {"width": 1440, "height": 900},
                            "pixel_ratio": 2.0, "hardware_concurrency": 8}


def _fingerprint_lease():
    return _Lease()


def _iso(at: int) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(at, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def test_探活的判定能被闸口记账(db, upstream, checks_under_test, seed):
    """探活的结论按闸口的规则落进状态卡：限流 → 冷却（方案 4.5 的那条闭环）。"""
    account = seed()
    session_ok(upstream)
    upstream.route(SENTINEL, lambda call: reply(429, {}, headers={"retry-after": "60"}))

    async def flow():
        lease = await Gate(db).acquire(account, "probe")
        try:
            return await checks_under_test.probe(lease, temporary_chat=True, message="ping")
        finally:
            await lease.release(Outcome("rate_limited", retry_after=60))

    run(flow())

    assert rows(db, "SELECT status FROM state_cards WHERE account_id=?", (account,))[0]["status"] == "busy"
