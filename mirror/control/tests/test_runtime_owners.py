"""运行态归属护栏（P0.3）。

这些测试钉的是"一个号同一时间只有一个写者"这件事在**协议层**的形状：

* claim 的所有权是排他的、可续期的、到期即空闲；
* 409 只回到期时间，不泄露持有实例的身份；
* 凭据和探针都只对 owner 开放；
* 分配器不会把一个被别的实例写着的号发出去；
* 兼容期（不带 instance_id）行为与改动前一致。
"""
from __future__ import annotations

import json

import httpx
import pytest

from mirror_control import clock, runtime
from tests.conftest import add_account

KEY = "internal"
HEADERS = {"x-mirror-internal-key": KEY}


def app_for(db):
    from fastapi.testclient import TestClient
    from mirror_control.web import build
    return TestClient(build(db, origin="https://control.test",
                            mirror_origin="https://mirror.test",
                            entry_key=KEY))


def claim(client, account_id="acc-1", instance_id="inst-a", ttl=120):
    return client.post("/internal/runtime/claim", headers=HEADERS,
                       json={"account_id": account_id,
                             "instance_id": instance_id, "ttl": ttl})


def release(client, account_id="acc-1", instance_id="inst-a"):
    return client.post("/internal/runtime/release", headers=HEADERS,
                       json={"account_id": account_id,
                             "instance_id": instance_id})


def test_migration_is_idempotent_and_creates_the_table(db):
    # 迁移台账已经跑过一次；再跑一次不能报错，也不能多出一张表。
    db.migrate()
    row = db.read_now(lambda c: c.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
        " AND name='runtime_owners'").fetchone())
    assert row is not None
    assert db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM schema_migrations WHERE version=10").fetchone()[0]) == 1


def test_claim_is_exclusive_and_reports_only_the_lease_expiry(db, at):
    with clock.frozen(at):
        add_account(db, "acc-1")
        with app_for(db) as client:
            first = claim(client, instance_id="inst-a")
            assert first.status_code == 200
            assert first.json()["claimed"] is True

            second = claim(client, instance_id="inst-b")
            assert second.status_code == 409
            body = second.json()
            assert body["error"] == "account_in_use"
            assert body["lease_until"] == at + 120
            # 不能泄露持有者身份，也不能顺手把凭据带出来。
            assert "instance_id" not in body
            assert "session_token_v2" not in body

            row = db.read_now(lambda c: dict(c.execute(
                "SELECT * FROM runtime_owners WHERE account_id='acc-1'").fetchone()))
            assert row["instance_id"] == "inst-a", "409 不能改写持有者"


def test_same_instance_renews_and_expiry_makes_the_account_free(db, at):
    with clock.frozen(at):
        add_account(db, "acc-1")
        with app_for(db) as client:
            assert claim(client, instance_id="inst-a", ttl=60).status_code == 200
            clock.advance(30)
            renewed = claim(client, instance_id="inst-a", ttl=60)
            assert renewed.status_code == 200
            assert renewed.json()["lease_until"] == at + 90

            # 到点即空闲：不需要任何人显式释放。
            clock.advance(60)
            taken = claim(client, instance_id="inst-b", ttl=60)
            assert taken.status_code == 200
            assert taken.json()["claimed"] is True
            owner = db.read_now(lambda c: runtime.owner_instance_on(c, "acc-1", clock.now()))
            assert owner == "inst-b"


def test_only_the_owner_can_release(db, at):
    with clock.frozen(at):
        add_account(db, "acc-1")
        with app_for(db) as client:
            assert claim(client, instance_id="inst-a").status_code == 200

            refused = release(client, instance_id="inst-b")
            assert refused.status_code == 409
            assert refused.json()["error"] == "not_owner"
            assert "instance_id" not in refused.json()
            assert db.read_now(lambda c: runtime.owner_instance_on(
                c, "acc-1", clock.now())) == "inst-a", "非 owner 释放生效了"

            assert release(client, instance_id="inst-a").json() == {"released": True}
            # 释放之后立刻可被接管，不用等 TTL。
            assert claim(client, instance_id="inst-b").status_code == 200


def test_release_of_an_unknown_account_is_a_harmless_noop(db, at):
    with clock.frozen(at):
        with app_for(db) as client:
            response = release(client, account_id="never-seen", instance_id="inst-a")
            assert response.status_code == 200
            assert response.json() == {"released": False}


def test_runtime_endpoints_require_the_internal_key(db, at):
    with clock.frozen(at):
        with app_for(db) as client:
            response = client.post("/internal/runtime/claim",
                                   json={"account_id": "acc-1",
                                         "instance_id": "inst-a", "ttl": 60})
            assert response.status_code == 403
            assert client.post("/internal/runtime/release",
                               json={"account_id": "acc-1",
                                     "instance_id": "inst-a"}).status_code == 403


# ---------------------------------------------------------------- 凭据


def test_credentials_refuse_a_non_owner_without_returning_any_credential(db, at):
    with clock.frozen(at):
        add_account(db, "acc-1")
        with app_for(db) as client:
            assert claim(client, instance_id="inst-a", ttl=60).status_code == 200

            # 兼容期：不带 instance_id 的旧镜像行为不变。
            legacy = client.post("/internal/account/credentials",
                                 headers=HEADERS, json={"account_id": "acc-1"})
            assert legacy.status_code == 200
            assert legacy.json()["session_token_v2"] == "synthetic-fixture"

            denied = client.post("/internal/account/credentials", headers=HEADERS,
                                 json={"account_id": "acc-1",
                                       "instance_id": "inst-b"})
            assert denied.status_code == 409
            body = denied.json()
            assert body["error"] == "account_in_use"
            assert "另一" not in body.get("detail", "")  # 只回英文固定串
            assert body["detail"] == "another instance is serving this account"
            assert body["lease_until"] == at + 60
            assert "session_token_v2" not in body
            assert "jar" not in body
            assert "access_token" not in body
            assert "instance_id" not in body

            owner = client.post("/internal/account/credentials", headers=HEADERS,
                                json={"account_id": "acc-1",
                                      "instance_id": "inst-a"})
            assert owner.status_code == 200

            # 过期即空闲：另一个实例这时可以拿到凭据。
            clock.advance(61)
            after = client.post("/internal/account/credentials", headers=HEADERS,
                                json={"account_id": "acc-1",
                                      "instance_id": "inst-b"})
            assert after.status_code == 200


def test_unknown_account_still_404s_for_every_caller(db, at):
    with clock.frozen(at):
        with app_for(db) as client:
            for body in ({"account_id": "missing"},
                         {"account_id": "missing", "instance_id": "inst-a"}):
                assert client.post("/internal/account/credentials", headers=HEADERS,
                                   json=body).status_code == 404


# ---------------------------------------------------------------- 分配器


def test_reserve_will_not_hand_out_an_account_held_by_another_instance(db, at):
    with clock.frozen(at):
        add_account(db, "acc-a")
        add_account(db, "acc-b")
        with app_for(db) as client:
            assert claim(client, account_id="acc-a", instance_id="inst-a").status_code == 200

            # 指定 acc-a：它是别人在写的号。
            refused = client.post("/internal/alloc/reserve", headers=HEADERS,
                                  json={"site": "public", "request_id": "r1",
                                        "preferred": "acc-a",
                                        "instance_id": "inst-b"})
            assert refused.status_code == 409
            assert refused.json()["error"] == "account_in_use"
            assert "instance_id" not in refused.json()

            # 不指定：候选集里不能出现 acc-a，只能拿 acc-b。
            picked = client.post("/internal/alloc/reserve", headers=HEADERS,
                                 json={"site": "public", "request_id": "r2",
                                       "instance_id": "inst-b"})
            assert picked.status_code == 200
            assert picked.json()["account_id"] == "acc-b"

            # 不带 instance_id：兼容期，所有账号仍然是候选。
            legacy = client.post("/internal/alloc/reserve", headers=HEADERS,
                                 json={"site": "public", "request_id": "r3"})
            assert legacy.status_code == 200


def test_alloc_release_requires_the_owner_of_the_account(db, at):
    with clock.frozen(at):
        add_account(db, "acc-a")
        with app_for(db) as client:
            assert claim(client, account_id="acc-a", instance_id="inst-a").status_code == 200
            reserved = client.post("/internal/alloc/reserve", headers=HEADERS,
                                   json={"site": "public", "request_id": "r1",
                                         "instance_id": "inst-a"})
            assert reserved.status_code == 200
            lease_id = reserved.json()["lease_id"]

            refused = client.post("/internal/alloc/release", headers=HEADERS,
                                  json={"site": "public", "lease_id": lease_id,
                                        "instance_id": "inst-b"})
            assert refused.status_code == 409
            assert refused.json()["error"] == "not_owner"

            assert client.post("/internal/alloc/release", headers=HEADERS,
                               json={"site": "public", "lease_id": lease_id,
                                     "instance_id": "inst-a"}).json() == {"released": True}


def test_borrowable_hides_accounts_held_by_another_instance_only_when_asked(db, at):
    with clock.frozen(at):
        add_account(db, "acc-a")
        add_account(db, "acc-b")
        with app_for(db) as client:
            assert claim(client, account_id="acc-a", instance_id="inst-a").status_code == 200

            with_id = client.get("/internal/alloc/borrowable", headers=HEADERS,
                                 params={"instance_id": "inst-b"}).json()["accounts"]
            assert [row["account_id"] for row in with_id] == ["acc-b"]

            without = client.get("/internal/alloc/borrowable",
                                 headers=HEADERS).json()["accounts"]
            assert {row["account_id"] for row in without} == {"acc-a", "acc-b"}


# ---------------------------------------------------------------- 探针路由


def _probe_handler(calls, *, instance_id, status=200, during=None):
    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        assert body.get("instance_id") == instance_id
        if during is not None:
            during()
        return httpx.Response(status, json={"page": 200, "api": 200,
                                            "signed_in": True,
                                            "identity_verified": True})
    return handler


@pytest.mark.asyncio
async def test_probe_carries_the_current_owner(db, at):
    from mirror_control.health_worker import cycle
    with clock.frozen(at):
        add_account(db, "acc-1")
        db.write_now(lambda c: runtime.claim_on(c, "acc-1", "inst-a", 600, at))
        calls = []
        client = httpx.AsyncClient(base_url="http://mirror.test",
                                   transport=httpx.MockTransport(
                                       _probe_handler(calls, instance_id="inst-a")))
        async with client:
            assert await cycle(db, client, KEY) == 1
        assert calls[0]["instance_id"] == "inst-a"
        assert db.read_now(lambda c: c.execute(
            "SELECT state FROM account_health WHERE account_id='acc-1'").fetchone()[0]) == "ok"


@pytest.mark.asyncio
async def test_probe_rejected_as_non_owner_is_not_recorded_as_account_health(db, at):
    from mirror_control.health_worker import cycle
    with clock.frozen(at):
        add_account(db, "acc-1")
        db.write_now(lambda c: runtime.claim_on(c, "acc-1", "inst-a", 600, at))
        calls = []
        client = httpx.AsyncClient(base_url="http://mirror.test",
                                   transport=httpx.MockTransport(
                                       _probe_handler(calls, instance_id="inst-a",
                                                      status=409)))
        async with client:
            await cycle(db, client, KEY)
        row = db.read_now(lambda c: dict(c.execute(
            "SELECT * FROM account_health WHERE account_id='acc-1'").fetchone()))
        assert row["state"] == "probe_failed"
        assert row["detail"] == "probe_not_owner"


@pytest.mark.asyncio
async def test_a_probe_whose_owner_changed_mid_flight_is_discarded(db, at):
    from mirror_control.health_worker import cycle
    with clock.frozen(at):
        add_account(db, "acc-1")
        db.write_now(lambda c: runtime.claim_on(c, "acc-1", "inst-a", 600, at))

        def takeover():
            # 探测进行中，旧实例失去归属、新实例接管。
            db.write_now(lambda c: runtime.release_on(c, "acc-1", "inst-a", at))
            db.write_now(lambda c: runtime.claim_on(c, "acc-1", "inst-b", 600, at))

        calls = []
        client = httpx.AsyncClient(base_url="http://mirror.test",
                                   transport=httpx.MockTransport(
                                       _probe_handler(calls, instance_id="inst-a",
                                                      during=takeover)))
        async with client:
            await cycle(db, client, KEY)
        row = db.read_now(lambda c: dict(c.execute(
            "SELECT * FROM account_health WHERE account_id='acc-1'").fetchone()))
        assert row["state"] == "probe_failed"
        assert row["detail"] == "probe_owner_changed"


@pytest.mark.asyncio
async def test_a_probe_without_an_owner_keeps_the_legacy_shape(db, at):
    from mirror_control.health_worker import cycle
    with clock.frozen(at):
        add_account(db, "acc-1")
        calls = []
        client = httpx.AsyncClient(base_url="http://mirror.test",
                                   transport=httpx.MockTransport(
                                       _probe_handler(calls, instance_id=None)))
        async with client:
            assert await cycle(db, client, KEY) == 1
        assert "instance_id" not in calls[0]
        assert db.read_now(lambda c: c.execute(
            "SELECT state FROM account_health").fetchone()[0]) == "ok"
