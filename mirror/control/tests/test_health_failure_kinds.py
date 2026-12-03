"""三种失败必须能分开：够不到 / 凭据旧了 / 号死了。

运维看到 `account_health.state` 后要能直接选处置：查网络、刷凭据、换号。
所以这里钉的不是「哪个状态更严重」，而是「哪条证据支持哪条结论」。
"""
from __future__ import annotations

from mirror_control import accounts, health

from tests.conftest import add_account


def _probe(**extra) -> dict:
    base = {
        "account_id": "acc-1", "page": 200, "api": 200, "signed_in": False,
        "challenge": False, "exit_ip": "192.0.2.1", "error": "",
    }
    base.update(extra)
    return base


def _anonymous(**extra) -> dict:
    """上游明确答匿名：身份接口返回 ua-* 用户。"""
    return _probe(identity_verified=False, identity_state="anonymous", **extra)


# ---------------------------------------------------------------- 判定


def test_探针用的是旧凭据_匿名结论算凭据旧了不算号死():
    state, detail = health.classify(_anonymous(credential_version=3),
                                    local_version=4)
    assert state == "stale_credential"
    assert "v3" in detail and "v4" in detail


def test_没有版本证据时不猜_仍按原来的会话失效():
    state, _ = health.classify(_anonymous(), local_version=4)
    assert state == "session_dead"


def test_探针用的是当前凭据_匿名就是会话失效():
    state, _ = health.classify(_anonymous(credential_version=4),
                               local_version=4)
    assert state == "session_dead"


def test_页面匿名_API拒绝_凭据旧时也不升级成死号():
    state, _ = health.classify(
        _probe(page=200, api=401, credential_version=2,
               identity_verified=False, identity_state="anonymous"),
        local_version=5)
    assert state == "stale_credential"


def test_record_on把探针版本和本地最新版本对起来(db, at):
    """接线测试：分类所需的本地事实由 record_on 自己查，不靠调用方传。"""
    add_account(db, "acc-1")  # v1
    db.write_now(lambda c: accounts.put_credentials_on(
        c, "acc-1", session_token="synthetic-rotated", at=at))  # v2

    state = db.write_now(lambda c: health.record_on(
        c, "acc-1", _anonymous(credential_version=1), at))
    assert state == "stale_credential"


def test_本地会话cookie过期_匿名结论算凭据旧了(db, at):
    add_account(db, "acc-1")
    db.write_now(lambda c: accounts.put_credentials_on(
        c, "acc-1", session_token="synthetic-rotated",
        cookie_expires={"__Secure-next-auth.session-token": at - 1}, at=at - 1))

    state = db.write_now(lambda c: health.record_on(
        c, "acc-1", _anonymous(), at))
    row = db.read_now(lambda c: c.execute(
        "SELECT * FROM account_health WHERE account_id='acc-1'").fetchone())

    assert state == "stale_credential"
    assert row["state"] == "stale_credential"
    # 凭据旧了不是「号坏了」，不能累计坏计数把结论推向死号。
    assert row["consecutive_bad"] == 0
    assert "过期" in row["detail"]


def test_凭据新鲜时匿名仍然是会话失效并且累计坏计数(db, at):
    add_account(db, "acc-1")

    state = db.write_now(lambda c: health.record_on(
        c, "acc-1", _anonymous(), at))
    row = db.read_now(lambda c: c.execute(
        "SELECT * FROM account_health WHERE account_id='acc-1'").fetchone())

    assert state == "session_dead"
    assert row["consecutive_bad"] == 1


def test_三种失败在健康页上是三句话(db, at):
    """运维据此选处置：查网络 / 刷凭据 / 换号。"""
    assert health.tone("probe_failed") == "warn"
    assert health.tone("stale_credential") == "warn"
    assert health.tone("session_dead") == "bad"
    assert len({
        health.LABEL["probe_failed"],
        health.LABEL["stale_credential"],
        health.LABEL["session_dead"],
    }) == 3
    assert len({
        health.ADVICE["probe_failed"],
        health.ADVICE["stale_credential"],
        health.ADVICE["session_dead"],
    }) == 3


def test_ok_之后凭据旧状态会消失(db, at):
    add_account(db, "acc-1")
    db.write_now(lambda c: health.record_on(c, "acc-1", _anonymous(), at))
    db.write_now(lambda c: accounts.put_credentials_on(
        c, "acc-1", session_token="synthetic-rotated",
        cookie_expires={"__Secure-next-auth.session-token": at - 1}, at=at - 1))
    assert db.write_now(lambda c: health.record_on(
        c, "acc-1", _anonymous(), at + 1)) == "stale_credential"

    assert db.write_now(lambda c: health.record_on(
        c, "acc-1", _probe(signed_in=True), at + 2)) == "ok"
    row = db.read_now(lambda c: c.execute(
        "SELECT * FROM account_health WHERE account_id='acc-1'").fetchone())
    assert row["state"] == "ok" and row["consecutive_bad"] == 0
