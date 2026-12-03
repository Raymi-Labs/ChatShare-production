"""探针必须如实多报两件事：这次 `/me` 带没带 Bearer，以及本连接加载的是哪一版凭据。

这两问都无法从既有字段推断，所以缺了它们，下游只能猜：

  * `bearer`：公益站的分类器要把「页面是登录态、API 200、身份未验证」分成
    「结论不明」（这次根本没带令牌）和「身份真的没通过」（明确带了令牌仍匿名）。
    镜像不报这个字段时，前一种只能被读成后一种。
  * `credential_version`：控制面要区分「上游说这个号没了」和「镜像还在用旧
    凭据」。版本号必须是**这条连接实际加载**的那一版，且不知道时不能编一个
    默认值——缺字段表示「不知道」，填 0 会被当成一个真实的旧版本。

这里只验证新增字段的语义和既有字段的回归，不放宽任何判据。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from curl_cffi.requests import Headers

from mirror.accounts import Account, StaticAccounts
from mirror.config import Settings
from mirror.pool import Pool
from mirror.upstream import Gate


def _settings(**overrides) -> Settings:
    base = dict(upstream_origin="https://chatgpt.com", proxy=None, cookies={},
                user_agent="fixture", originator="", account_id="account-1")
    base.update(overrides)
    return Settings(**base)


def _response(status: int = 200, *, body=None, text: str = ""):
    """The small slice of a curl_cffi response the probe touches."""
    return SimpleNamespace(status_code=status, headers=Headers(), text=text,
                           content=text.encode(), json=lambda: body)


def _signed_in_page() -> str:
    # `_signed_in` 的判据就是页面里有没有账号自己的东西。
    return '<html>"email":"private@example.test","planType":"plus"</html>'


async def test_probe_reports_bearer_true_when_me_carried_token(monkeypatch):
    """带了可用令牌：`/me` 真的收到 Authorization，`bearer` 必须是 True。"""
    gate = Gate(_settings())
    sent = {}

    async def token():
        return "synthetic-current-bearer"

    async def get(url, **kwargs):
        if url.endswith("/backend-api/me"):
            sent["authorization"] = kwargs.get("headers", {}).get("Authorization")
            return _response(body={"id": "user-1", "account_id": "account-1",
                                   "email": "private@example.test"})
        if "/accounts/check/" in url:
            return _response(body={"accounts": {"account-1": {
                "account": {"plan_type": "plus"}}}})
        if url.endswith("/cdn-cgi/trace"):
            return _response(text="ip=192.0.2.7\n")
        return _response(text=_signed_in_page())

    monkeypatch.setattr(gate, "access_token", token)
    monkeypatch.setattr(gate._session, "get", get)
    try:
        result = await gate.probe()
    finally:
        await gate.aclose()

    assert sent["authorization"] == "Bearer synthetic-current-bearer"
    assert result["bearer"] is True
    assert result["identity_state"] == "verified"
    assert result["identity_verified"] is True
    # 令牌本身不能进探针结果。
    assert "synthetic-current-bearer" not in str(result)


async def test_probe_reports_bearer_false_when_me_had_no_token(monkeypatch):
    """无令牌（cookie-only）：页面登录、API 200，但 `bearer` 必须是 False。

    这正是分类器要分开的那一类：上游对 cookie-only 的 `/me` 可能答匿名 200。
    """
    gate = Gate(_settings())
    sent = {}

    async def no_token():
        return ""

    async def get(url, **kwargs):
        if url.endswith("/backend-api/me"):
            sent["authorization"] = kwargs.get("headers", {}).get("Authorization")
            return _response(body={"id": "ua-guest"})
        if "/accounts/check/" in url:
            return _response(body={"accounts": {}})
        if url.endswith("/cdn-cgi/trace"):
            return _response(text="ip=192.0.2.7\n")
        return _response(text=_signed_in_page())

    monkeypatch.setattr(gate, "access_token", no_token)
    monkeypatch.setattr(gate._session, "get", get)
    try:
        result = await gate.probe()
    finally:
        await gate.aclose()

    assert "authorization" not in sent or not sent["authorization"]
    assert result["bearer"] is False
    assert result["signed_in"] is True
    assert result["api"] == 200
    assert result["identity_state"] == "anonymous"
    assert result["identity_verified"] is False


async def test_probe_reports_the_credential_version_loaded_by_the_connection(
        tmp_path, monkeypatch):
    """版本号来自连接实际加载的那一版，而不是 binding_version。"""
    async def no_prime(self):
        return None

    monkeypatch.setattr(Gate, "prime", no_prime)

    account = Account(
        account_id="acc-version",
        plan="plus",
        cookies={"__Secure-next-auth.session-token": "session-cookie"},
        user_agent="MirrorTest/version",
        originator="chatgpt.com",
        version=7,            # 这一版凭据
        binding_version=11,   # 服务配置版本：不能被当成凭据版本报出去
        seats=3,
    )
    settings = _settings(upstream_origin="http://127.0.0.1:9",
                         state_dir=str(tmp_path))
    pool = Pool(settings, StaticAccounts([account]))
    try:
        worker = await pool.worker("acc-version")
        assert worker.version == 7
        gate = worker.gate
        assert getattr(gate.jar, "identity", {}).get("version") == 7

        async def token():
            return "synthetic-current-bearer"

        async def get(url, **kwargs):
            if url.endswith("/backend-api/me"):
                return _response(body={"id": "user-1",
                                       "account_id": "acc-version",
                                       "email": "private@example.test"})
            if "/accounts/check/" in url:
                return _response(body={"accounts": {"acc-version": {
                    "account": {"plan_type": "plus"}}}})
            if url.endswith("/cdn-cgi/trace"):
                return _response(text="ip=192.0.2.7\n")
            return _response(text=_signed_in_page())

        monkeypatch.setattr(gate, "access_token", token)
        monkeypatch.setattr(gate._session, "get", get)
        result = await gate.probe()

        assert result["credential_version"] == 7
        assert result["credential_version"] != worker.binding_version
    finally:
        await pool.aclose()


async def test_probe_omits_credential_version_when_unknown(monkeypatch):
    """不知道就**不输出字段**：缺字段是「不知道」，0 会被读成真实的旧版本。"""
    gate = Gate(_settings())      # 没有状态目录，也就没有加载版本的记号

    async def token():
        return "synthetic-current-bearer"

    async def get(url, **kwargs):
        if url.endswith("/backend-api/me"):
            return _response(body={"id": "user-1", "account_id": "account-1",
                                   "email": "private@example.test"})
        if "/accounts/check/" in url:
            return _response(body={"accounts": {"account-1": {
                "account": {"plan_type": "plus"}}}})
        if url.endswith("/cdn-cgi/trace"):
            return _response(text="ip=192.0.2.7\n")
        return _response(text=_signed_in_page())

    monkeypatch.setattr(gate, "access_token", token)
    monkeypatch.setattr(gate._session, "get", get)
    try:
        result = await gate.probe()
    finally:
        await gate.aclose()

    assert "credential_version" not in result
    assert result["identity_verified"] is True


async def test_probe_existing_fields_keep_their_names_and_meaning(monkeypatch):
    """只增不改：原有字段一个不少、取值含义不变。"""
    gate = Gate(_settings())

    page = _signed_in_page()

    async def token():
        return "synthetic-current-bearer"

    async def get(url, **kwargs):
        if url.endswith("/backend-api/me"):
            return _response(body={"id": "user-1", "account_id": "account-1",
                                   "email": "private@example.test"})
        if "/accounts/check/" in url:
            return _response(body={"accounts": {"account-1": {
                "account": {"plan_type": "pro"}}}})
        if url.endswith("/cdn-cgi/trace"):
            return _response(text="ip=192.0.2.7\n")
        return _response(text=page)

    monkeypatch.setattr(gate, "access_token", token)
    monkeypatch.setattr(gate._session, "get", get)
    try:
        result = await gate.probe()
    finally:
        await gate.aclose()

    expected = {
        "account_id": "account-1",
        "page": 200,
        "api": 200,
        "signed_in": True,
        "challenge": False,
        "exit_ip": "192.0.2.7",
        "bytes": len(page.encode()),
        "error": "",
        "identity_verified": True,
        "identity_state": "verified",
        "tier_state": "verified",
        "plan_status": 200,
        "plan_type": "pro",
        "device_match": None,
        "probe_stage": "complete",
    }
    for key, value in expected.items():
        assert result[key] == value, key
    # 新增字段不替换、不重命名任何旧字段。
    assert "bearer" in result and "credential_version" not in result
    assert "private@example.test" not in str(result)


@pytest.mark.parametrize("plan,verified", [("plus", True), ("pro", True),
                                           ("free", False), ("guest", False)])
async def test_probe_identity_verified_still_requires_a_paid_plan(
        monkeypatch, plan, verified):
    """`identity_verified` 的现有语义不变：身份 + 付费套餐缺一不可。"""
    gate = Gate(_settings())

    async def token():
        return "synthetic-current-bearer"

    async def get(url, **kwargs):
        if url.endswith("/backend-api/me"):
            return _response(body={"id": "user-1", "account_id": "account-1",
                                   "email": "private@example.test"})
        if "/accounts/check/" in url:
            return _response(body={"accounts": {"account-1": {
                "account": {"plan_type": plan}}}})
        if url.endswith("/cdn-cgi/trace"):
            return _response(text="ip=192.0.2.7\n")
        return _response(text=_signed_in_page())

    monkeypatch.setattr(gate, "access_token", token)
    monkeypatch.setattr(gate._session, "get", get)
    try:
        result = await gate.probe()
    finally:
        await gate.aclose()

    assert result["bearer"] is True
    assert result["identity_state"] == "verified"
    assert result["identity_verified"] is verified
    assert result["tier_state"] == ("verified" if verified else "not_paid")
