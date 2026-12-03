"""宿主侧 worker 的纯逻辑：把导出的浏览器会话变成 carpool 的一版凭据。

不碰网络：HTTP 那一层（urllib）只在真机上跑；这里测的是「拿到导出结果之后
写成什么」——那正是最容易悄悄写错的地方（会话 cookie 拆成 .0/.1、指纹版本、
出口、把停用的号启用）。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from mirror_control import accounts, slots
from tests.conftest import add_account

_SPEC = importlib.util.spec_from_file_location(
    "slot_worker", Path(__file__).resolve().parents[1]
    / "worker" / "worker.py")
worker = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(worker)

CONFIG = {"relay_socks": "socks5h://172.20.0.1:11180", "webchat": {}}


def _job(db, account_id: str = "acc-1") -> dict:
    from mirror_control import clock
    add_account(db, account_id, profile=False)
    from tests.conftest import route_account
    route_account(db,account_id)
    return _next_job(db, account_id)


def _next_job(db, account_id="acc-1"):
    from mirror_control import clock
    db.write_now(lambda c: slots.enqueue_on(c, account_id, slots.EXPORT, at=clock.now()))
    return db.write_now(lambda c: slots.claim_next_on(c, clock.now()))


def _payload(**extra) -> dict:
    base = {
        "schema_version": 2, "account_id": "acc-1",
        "upstream_identity": {"account_id":"acc-1", "user_id":"user-fixture"},
        "cookies": [
            {"name": "__Secure-next-auth.session-token", "value": "whole-token"},
            {"name": "oai-did", "value": "device-from-vm"},
        ],
        "user_agent": "Mozilla/5.0 (X11; Linux x86_64; rv:156.0) Gecko/20100101 Firefox/156.0",
        "exit_ip": "20.222.9.235",
        "plan": "pro",
        "email": "x@example.com",
        "screen": {"width": 1366, "height": 768},
        "viewport": {"width": 1366, "height": 657},
        "pixel_ratio": 1.0,
        "hardware_concurrency": 2,
        "platform": "Linux x86_64",
    }
    base.update(extra)
    base["cookies"] = [{"domain":".chatgpt.com","path":"/","expires":-1, **c} for c in base["cookies"]]
    return base


def _egress(db) -> str:
    from mirror_control import slots
    return db.write_now(lambda c: slots.ensure_relay_egress_on(
        c, CONFIG["relay_socks"], "test", 1))


def test_会话令牌整块时直接用():
    assert worker.session_token(_payload()["cookies"]) == "sess-whole-token"


def test_拆分的大令牌按顺序拼回去():
    cookies = [
        {"name": "__Secure-next-auth.session-token.1", "value": "second"},
        {"name": "__Secure-next-auth.session-token.0", "value": "first"},
    ]
    assert worker.session_token(cookies) == "sess-first|||second"


def test_UA_映射到_curl_cffi_认识的_Firefox():
    assert worker.fingerprint_of("rv:156.0") == "firefox147"
    assert worker.fingerprint_of("rv:145.0") == "firefox144"
    assert worker.fingerprint_of("rv:136.0") == "firefox135"
    assert worker.fingerprint_of("rv:120.0") == "firefox"
    assert worker.fingerprint_of("") == "firefox"


def test_中继必须用_socks5h(tmp_path, monkeypatch):
    """socks5:// 的本地解析在 chatgpt.com 上必现握手失败（IPv6）。"""
    import json
    path = tmp_path / "config.json"
    monkeypatch.setattr(worker, "CONFIG_PATH", str(path))
    path.write_text(json.dumps({"db": "x", "relay_socks": "socks5://172.20.0.1:11180"}))
    path.chmod(0o600)
    with pytest.raises(SystemExit):
        worker.load_config()
    path.write_text(json.dumps({"db": "x", "relay_socks":
                                "socks5h://172.20.0.1:11180", "webchat": {}}))
    assert worker.load_config()["relay_socks"].startswith("socks5h://")


def test_worker_rejects_readable_or_symlink_configuration(tmp_path, monkeypatch):
    import json

    path = tmp_path / "config.json"
    path.write_text(json.dumps({"db": "x", "relay_socks": "socks5h://proxy.test:1080"}))
    path.chmod(0o644)
    monkeypatch.setattr(worker, "CONFIG_PATH", str(path))
    with pytest.raises(SystemExit, match="0600"):
        worker.load_config()
    path.chmod(0o600)
    link = tmp_path / "linked.json"
    link.symlink_to(path)
    monkeypatch.setattr(worker, "CONFIG_PATH", str(link))
    with pytest.raises(SystemExit, match="0600"):
        worker.load_config()


def test_普通刷新保留固定档案_只更新凭据(db):
    """浏览器升级/设备 cookie 变化不能悄悄改掉「这个号是哪台机器」。"""
    job = _job(db)
    egress_id = _egress(db)
    worker.apply_export(db, CONFIG, job, _payload(), egress_id, "Asia/Tokyo",
                        expected=("fixture-vm", 0))

    changed = _payload(
        user_agent="Mozilla/5.0 (X11; Linux x86_64; rv:160.0) Gecko/20100101 Firefox/160.0",
        cookies=[{"name": "__Secure-next-auth.session-token", "value": "new-token"},
                 {"name": "oai-did", "value": "device-after-upgrade"}])
    worker.apply_export(db, CONFIG, _next_job(db), changed, egress_id, "Asia/Tokyo",
                        expected=("fixture-vm", 1))

    cred = db.read_now(lambda c: accounts.credentials_for_on(c, "acc-1"))
    assert cred["session_token_v2"] == "sess-new-token"
    assert cred["client"]["device_id"] == "device-from-vm", "档案被悄悄改了"
    assert cred["client"]["user_agent"].endswith("Firefox/156.0")
    row = db.read_now(lambda c: accounts.get_on(c, "acc-1"))
    assert row["serving_revision"] == 2


def test_导出期间换绑就丢弃结果(db):
    job = _job(db)
    egress_id = _egress(db)
    with pytest.raises(RuntimeError):
        worker.apply_export(db, CONFIG, job, _payload(), egress_id, "Asia/Tokyo",
                            expected=("vm-other", 0))
    cred = db.read_now(lambda c: accounts.credentials_for_on(c, "acc-1"))
    assert cred is None, "绑定已经变了，不能写进新绑定"


def test_中继可以按槽位映射(db):
    assert worker.relay_for({"relay_socks": "socks5h://a:1"}, "s") == "socks5h://a:1"
    assert worker.relay_for(
        {"relay_socks": {"s1": "socks5h://a:1", "s2": "socks5h://b:2"}},
        "s2") == "socks5h://b:2"
    with pytest.raises(RuntimeError):
        worker.relay_for({"relay_socks": {"s1": "socks5h://a:1"}}, "s2")


def test_导出写成新的凭据版本_并把号指到中继出口(db):
    job = _job(db)
    egress_id = _egress(db)
    version = worker.apply_export(db, CONFIG, job, _payload(), egress_id,
                                  "Asia/Tokyo")

    assert version == 1
    cred = db.read_now(lambda c: accounts.credentials_for_on(c, "acc-1"))
    assert cred["session_token_v2"] == "sess-whole-token"
    assert cred["user_agent"].startswith("Mozilla/5.0")
    assert cred["proxy"] == "socks5h://172.20.0.1:11180"
    # 档案也写进去了：镜像拿到的第一次就是这个号的一台固定机器。
    profile = cred["client"]
    assert profile["fingerprint"] == "firefox147"
    assert profile["timezone"] == "Asia/Tokyo"
    assert profile["device_id"] == "device-from-vm"
    assert (profile["screen_width"], profile["screen_height"]) == (1366, 768)
    assert profile["locale"] == "zh-CN"

    row = db.read_now(lambda c: accounts.get_on(c, "acc-1"))
    assert row["fingerprint"] == "firefox147"
    assert row["slot_state"] == "ready"
    assert row["serving_revision"] == 1
    assert row["client_egress_id"] == egress_id

    done = db.read_now(lambda c: c.execute(
        "SELECT state FROM slot_jobs WHERE id=?", (job["id"],)).fetchone())
    assert done["state"] == "done"


def test_不完整的导出不写任何东西(db):
    job = _job(db)
    egress_id = _egress(db)
    with pytest.raises(RuntimeError):
        worker.apply_export(db, CONFIG, job, _payload(cookies=[], user_agent=""),
                            egress_id, "Asia/Tokyo")
    assert db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) n FROM account_credentials").fetchone()["n"]) == 0


def test_停用的号不被导出启用(db):
    job = _job(db)
    egress_id = _egress(db)
    db.write_now(lambda c: c.execute(
        "UPDATE accounts SET status='paused' WHERE account_id='acc-1'"))
    with pytest.raises(RuntimeError):
        worker.apply_export(db, CONFIG, job, _payload(), egress_id, "Asia/Tokyo")
    assert db.read_now(lambda c: accounts.get_on(c, "acc-1"))["status"] == "paused"


@pytest.fixture(autouse=True)
def verified_test_session(monkeypatch):
    monkeypatch.setattr(worker.export_validation, 'session_identity',
        lambda *args: {'account_id':'acc-1','user_id':'user-fixture'})
