"""镜像侧的运行态归属（P0.3）。

这里的重点不是控制面的协议（那在 `control/tests/test_runtime_owners.py`），
而是镜像**真的**在拿凭据之前认领、拿不到就不建 Worker、以及失去归属之后
把已经建好的连接收掉。
"""
from __future__ import annotations

import time
from dataclasses import replace

from curl_cffi.requests import RequestsError

from mirror.accounts import (Account, Accounts, CarpoolAccounts,
                             StaticAccounts)
from mirror.config import Settings
from mirror.pool import Pool


def _settings(tmp_path, **extra) -> Settings:
    base = Settings(
        upstream_origin="http://127.0.0.1:1",
        proxy=None,
        cookies={},
        user_agent="MirrorTest/template",
        originator="chatgpt.com",
        access_token="",
        plan_type="plus",
        state_dir=str(tmp_path),
    )
    return replace(base, **extra)


def _account(account_id: str = "acc-test") -> Account:
    return Account(account_id=account_id, plan="plus",
                   cookies={"__Secure-next-auth.session-token": "synthetic"},
                   user_agent="MirrorTest/account", originator="chatgpt.com",
                   access_token="token", seats=3)


class CountingAccounts(Accounts):
    """记一次 get，用来证明"非 owner 连凭据都没取"。"""

    def __init__(self, account: Account) -> None:
        self.account = account
        self.calls = 0

    async def get(self, account_id: str):
        self.calls += 1
        return self.account


async def test_instance_id_is_persisted_and_stable_across_restarts(monkeypatch, tmp_path):
    monkeypatch.delenv("MIRROR_INSTANCE_ID", raising=False)
    settings = _settings(tmp_path)
    first = Pool(settings, StaticAccounts([]))
    generated = first.instance_id
    assert generated
    assert (tmp_path / "instance-id").read_text().strip() == generated
    await first.aclose()

    # 重启之后还是同一个身份：否则旧租约还在 TTL 里，新进程会被自己挡在外面。
    second = Pool(settings, StaticAccounts([]))
    assert second.instance_id == generated
    await second.aclose()


async def test_explicit_instance_id_wins(monkeypatch, tmp_path):
    monkeypatch.setenv("MIRROR_INSTANCE_ID", "deployment-blue")
    pool = Pool(_settings(tmp_path), StaticAccounts([]))
    assert pool.instance_id == "deployment-blue"
    await pool.aclose()


async def test_a_static_registry_never_calls_the_control_plane(tmp_path):
    """进程内静态凭据没有第二个写者，护栏不该往控制面打网络。

    这条也是测试隔离的底线：静态夹具即使带着 `control_origin`（探活用），
    也不该把请求发到外部地址。
    """
    settings = _settings(tmp_path, control_origin="http://control.invalid",
                         control_key="k")
    pool = Pool(settings, StaticAccounts([_account()]))
    assert pool._owner_guard is False
    assert await pool._claim("acc-test") is True
    await pool.aclose()


async def test_a_409_claim_means_no_worker_and_no_credentials_fetch(tmp_path, caplog):
    settings = _settings(tmp_path, control_origin="http://control.invalid",
                         control_key="k")
    registry = CountingAccounts(_account())
    pool = Pool(settings, registry)

    async def claimed_by_someone_else(action, body):
        assert action == "claim"
        return 409, {"error": "account_in_use", "lease_until": 12345}

    pool._owner_post = claimed_by_someone_else
    with caplog.at_level("WARNING", logger="mirror.pool"):
        assert await pool.worker("acc-test") is None
    assert registry.calls == 0, "非 owner 不应该去取凭据"
    assert "acc-test" not in pool._workers
    assert "another mirror instance holds the runtime" in caplog.text
    await pool.aclose()


async def test_an_old_control_without_the_endpoint_degrades_to_legacy(tmp_path):
    settings = _settings(tmp_path, control_origin="http://control.invalid",
                         control_key="k")
    pool = Pool(settings, CountingAccounts(_account()))

    async def missing(action, body):
        return None                      # 404：旧控制面

    pool._owner_post = missing
    assert await pool._claim("acc-test") is True
    assert pool._owner_guard is False, "没有端点的控制面应该让整个进程降级"
    await pool.aclose()


async def test_a_transport_error_fails_open_but_does_not_claim_ownership(tmp_path):
    settings = _settings(tmp_path, control_origin="http://control.invalid",
                         control_key="k")
    pool = Pool(settings, CountingAccounts(_account()))
    calls = []

    async def unreachable(action, body):
        calls.append(action)
        raise RequestsError("connection refused")

    pool._owner_post = unreachable
    assert await pool._claim("acc-test") is True, "控制面抖动不能掐断付费流量"
    assert "acc-test" not in pool._claimed, "够不到控制面时不能假装自己是 owner"
    # 重试窗口内不再打网络，避免每个请求都白等一跳。
    assert await pool._claim("acc-test") is True
    assert calls == ["claim"]
    await pool.aclose()


async def test_a_successful_claim_marks_ownership_and_starts_heartbeat(tmp_path):
    settings = _settings(tmp_path, control_origin="http://control.invalid",
                         control_key="k")
    pool = Pool(settings, CountingAccounts(_account()))
    bodies = []

    async def granted(action, body):
        bodies.append((action, dict(body)))
        return 200, {"claimed": True, "lease_until": 999}

    pool._owner_post = granted
    assert await pool._claim("acc-test") is True
    assert "acc-test" in pool._claimed
    assert bodies[0][0] == "claim"
    assert bodies[0][1]["instance_id"] == pool.instance_id
    assert bodies[0][1]["ttl"] > 0
    assert pool._owner_task is not None
    await pool.aclose()


async def test_losing_ownership_tears_down_the_built_worker(tmp_path):
    settings = _settings(tmp_path, control_origin="http://control.invalid",
                         control_key="k")
    pool = Pool(settings, CountingAccounts(_account()))
    worker = pool._build(_account())
    pool._workers["acc-test"] = worker
    pool._claimed.add("acc-test")

    await pool._drop("acc-test", "runtime ownership lost")

    assert "acc-test" not in pool._workers
    assert "acc-test" not in pool._claimed
    await pool.aclose()


async def test_credentials_request_carries_the_instance_id():
    registry = CarpoolAccounts("http://unused", "key")
    sent = {}

    class Response:
        status_code = 200

        def json(self):
            return {"account_id": "acc-test", "version": 1}

    class Session:
        async def post(self, url, json=None, headers=None, timeout=None):
            sent["json"] = json
            return Response()

    registry.bind_instance("inst-z")
    registry._session = Session()
    account = await registry._ask("acc-test")
    assert account is not None
    assert sent["json"] == {"account_id": "acc-test", "instance_id": "inst-z"}


async def test_a_409_from_credentials_is_not_served_from_cache():
    """缓存里的凭据可能已经是另一个实例正在轮换的旧 token。"""
    registry = CarpoolAccounts("http://unused", "key")
    registry.bind_instance("inst-z")

    class Response:
        status_code = 409

    class Session:
        async def post(self, url, json=None, headers=None, timeout=None):
            return Response()

    account = _account()
    registry._session = Session()
    registry._cache["acc-test"] = (account, time.monotonic() - 10_000)
    assert await registry.get("acc-test") is None


async def test_an_old_control_still_gets_the_legacy_credentials_body():
    registry = CarpoolAccounts("http://unused", "key")
    sent = {}

    class Response:
        status_code = 200

        def json(self):
            return {"account_id": "acc-test", "version": 1}

    class Session:
        async def post(self, url, json=None, headers=None, timeout=None):
            sent["json"] = json
            return Response()

    registry._session = Session()
    await registry._ask("acc-test")
    assert "instance_id" not in sent["json"]


def test_probe_from_another_instance_is_rejected_before_any_work(tmp_path):
    from fastapi.testclient import TestClient
    from mirror.app import create_app

    settings = _settings(tmp_path, control_origin="http://control.invalid",
                         control_key="probe-key")
    pool = Pool(settings, StaticAccounts([_account()]))
    with TestClient(create_app(pool)) as client:
        response = client.post("/internal/probe",
                               headers={"x-mirror-internal-key": "probe-key"},
                               json={"account_id": "acc-test",
                                     "instance_id": "some-other-instance"})
        assert response.status_code == 409
        assert response.json()["error"] == "not_owner"
    assert "acc-test" not in pool._workers, "被拒绝的探针不该建 Worker"
