"""为没有档案的号建档：出口探测、地理固化、老号回填。

不连网络：探针和地理查询都是注入的假函数。真实的一次性探测发生在部署后
的 `python -m carpool.profiles --missing`。
"""
from __future__ import annotations

import asyncio
import json

from carpool import accounts, admin, audit, profiles
from tests.conftest import add_account


def _egress(db, url="socks5://127.0.0.1:1080") -> str:
    return db.write_now(lambda c: admin.add_egress_on(c, url, "", 3, "test", 1))


def _account(db, account_id="acc-1", egress_id=None, slot_id=""):
    add_account(db, account_id, egress_id=egress_id, profile=False)
    db.write_now(lambda c: accounts.put_credentials_on(
        c, account_id, session_token="st", user_agent="UA",
        jar={"oai-did": "device-from-jar"}))
    if slot_id:
        db.write_now(lambda c: c.execute(
            "UPDATE accounts SET slot_id=? WHERE account_id=?",
            (slot_id, account_id)))
    return account_id


def _probe(exit_ip="203.0.113.7"):
    async def probe(account_id):
        return {"exit_ip": exit_ip}
    return probe


def _lookup(zone="Asia/Tokyo"):
    def lookup(ip):
        return {"exit_ip": ip, "timezone": zone}
    return lookup


def test_建档_探测一次并把地理固化进出口配置(db):
    egress_id = _egress(db)
    _account(db, egress_id=egress_id)
    result = asyncio.run(profiles.ensure_one(
        db, "acc-1", probe=_probe(), lookup=_lookup()))

    assert result["status"] == "created"
    row = db.read_now(lambda c: accounts.get_on(c, "acc-1"))
    profile = json.loads(row["client_profile"])
    assert profile["timezone"] == "Asia/Tokyo"
    assert profile["locale"] == "zh-CN"
    assert profile["device_id"] == "device-from-jar", "账号自己的设备号要沿用"
    assert row["client_egress_id"] == egress_id
    assert row["fingerprint"] == profile["fingerprint"], "TLS 指纹要跟着档案走"

    egress = db.read_now(lambda c: c.execute(
        "SELECT exit_ip, timezone FROM egress WHERE egress_id=?",
        (egress_id,)).fetchone())
    assert (egress["exit_ip"], egress["timezone"]) == ("203.0.113.7", "Asia/Tokyo")

    actions = [r["action"] for r in db.read_now(lambda c: c.execute(
        "SELECT action FROM audit_events").fetchall())]
    assert audit.ACCOUNT_STATE in actions


def test_已有地理配置就不再探测(db):
    egress_id = _egress(db)
    db.write_now(lambda c: c.execute(
        "UPDATE egress SET exit_ip='198.51.100.9', timezone='Europe/Berlin'"
        " WHERE egress_id=?", (egress_id,)))
    _account(db, egress_id=egress_id)

    async def never(account_id):
        raise AssertionError("不该探测：出口已经固化了")

    result = asyncio.run(profiles.ensure_one(db, "acc-1", probe=never))
    assert result["status"] == "created"
    assert json.loads(db.read_now(lambda c: accounts.get_on(
        c, "acc-1"))["client_profile"])["timezone"] == "Europe/Berlin"


def test_建档会推进服务配置版本(db):
    """档案是「这个号怎么服务乘客」的一部分，镜像必须看得见它变了。

    只看凭据版本的镜像会继续用建档前的那套连接（没有垫片、没有头归一化），
    而库里、健康页上一切看起来都正常。
    """
    egress_id = _egress(db)
    _account(db, egress_id=egress_id)
    before = db.read_now(lambda c: accounts.get_on(c, "acc-1"))["serving_revision"]

    asyncio.run(profiles.ensure_one(db, "acc-1", probe=_probe(), lookup=_lookup()))

    after = db.read_now(lambda c: accounts.get_on(c, "acc-1"))["serving_revision"]
    assert after == before + 1


def test_探测失败就不建档(db):
    egress_id = _egress(db)
    _account(db, egress_id=egress_id)

    async def unreachable(account_id):
        return None

    result = asyncio.run(profiles.ensure_one(
        db, "acc-1", probe=unreachable, lookup=_lookup()))
    assert result["status"] == "probe_failed"
    assert db.read_now(lambda c: accounts.get_on(c, "acc-1"))["client_profile"] == ""


def test_地理查不到就不建档(db):
    egress_id = _egress(db)
    _account(db, egress_id=egress_id)
    result = asyncio.run(profiles.ensure_one(
        db, "acc-1", probe=_probe(), lookup=lambda ip: None))
    assert result["status"] == "geo_failed"
    assert db.read_now(lambda c: accounts.get_on(c, "acc-1"))["client_profile"] == ""


def test_槽位号留给宿主_worker(db):
    egress_id = _egress(db)
    _account(db, egress_id=egress_id, slot_id="vm-1")
    result = asyncio.run(profiles.ensure_one(db, "acc-1", probe=_probe()))
    assert result["status"] == "slot_pending"


def test_已经有档案就跳过(db):
    egress_id = _egress(db)
    _account(db, egress_id=egress_id)
    asyncio.run(profiles.ensure_one(db, "acc-1", probe=_probe(), lookup=_lookup()))
    assert asyncio.run(profiles.ensure_one(
        db, "acc-1", probe=_probe(), lookup=_lookup()))["status"] == "present"


def test_回填只碰缺档案的在用号(db):
    egress_id = _egress(db)
    _account(db, "acc-1", egress_id=egress_id)
    _account(db, "acc-2", egress_id=egress_id)
    db.write_now(lambda c: c.execute(
        "UPDATE accounts SET status='paused' WHERE account_id='acc-2'"))
    results = asyncio.run(profiles.ensure_missing(db))
    assert [item["account_id"] for item in results] == ["acc-1"]
