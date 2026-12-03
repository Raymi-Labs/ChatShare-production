"""新销售的闸门：证不出来的号不卖，但已经在坐的席位不动。

名单的语义分两层：
  * 上游明确说不可用（session_dead / anonymous_credential / api_mismatch /
    no_credential）——不卖；
  * 这次没证明它可用（stale_credential / probe_failed / absent）——同样不卖，
    但绝不能因此停掉现有席位。
"""
from __future__ import annotations

import pytest

from mirror_control import clock, serviceability
from tests.conftest import add_account


def _health(db, state: str, at: int) -> None:
    db.write_now(lambda c: c.execute(
        "INSERT INTO account_health(account_id,state,checked_at) VALUES ('acc-1',?,?) "
        "ON CONFLICT(account_id) DO UPDATE SET state=excluded.state,"
        "checked_at=excluded.checked_at", (state, at)))


@pytest.mark.parametrize("state", [
    "session_dead", "anonymous_credential", "api_mismatch", "no_credential",
    "stale_credential", "probe_failed", "absent",
])
def test_证不出可用的状态一律不卖新单(state, db, at):
    with clock.frozen(at):
        add_account(db)
        _health(db, state, at)
        assert db.read_now(lambda c: serviceability.get_on(c, "acc-1", at=at)) is None


@pytest.mark.parametrize("state", ["stale_credential", "probe_failed", "absent"])
def test_没验成功不等于号死了_现有席位照常服务(state, db, at):
    """probe_failed / absent / stale_credential 都是「现在别卖」，不是停服。

    凭据路径（serviceable）本来就不读健康状态；这条测试钉住它不被新语义
    顺手改掉。
    """
    with clock.frozen(at):
        add_account(db)
        _health(db, state, at)
        assert db.read_now(lambda c: serviceability.serviceable_on(c, "acc-1")) is not None


def test_凭据旧了和会话失效在库里是两个状态_但都不放行(db, at):
    with clock.frozen(at):
        add_account(db)

        _health(db, "stale_credential", at)
        stale = db.read_now(lambda c: c.execute(
            "SELECT state FROM account_health WHERE account_id='acc-1'").fetchone())
        assert stale["state"] == "stale_credential"
        assert db.read_now(lambda c: serviceability.get_on(c, "acc-1", at=at)) is None

        _health(db, "session_dead", at)
        dead = db.read_now(lambda c: c.execute(
            "SELECT state FROM account_health WHERE account_id='acc-1'").fetchone())
        assert dead["state"] == "session_dead"
        assert dead["state"] != stale["state"]
        assert db.read_now(lambda c: serviceability.get_on(c, "acc-1", at=at)) is None


def test_恢复成ok之后新销售资格自动回来(db, at):
    with clock.frozen(at):
        add_account(db)
        _health(db, "stale_credential", at)
        assert db.read_now(lambda c: serviceability.get_on(c, "acc-1", at=at)) is None

        _health(db, "ok", at)
        assert db.read_now(lambda c: serviceability.get_on(c, "acc-1", at=at)) is not None


def test_没有健康记录的号仍按原规则判定(db, at):
    """新名单只认明确的状态值；没有健康行不是「证不出来」。"""
    with clock.frozen(at):
        add_account(db)
        assert db.read_now(lambda c: serviceability.get_on(c, "acc-1", at=at)) is not None


@pytest.mark.parametrize("state", [
    "ok", "soft_limited", "rate_limited", "cf_challenge", "unreachable",
    "upstream_error", "egress_drift", "unknown",
])
def test_既有商业判定不变_其余状态仍然可售(state, db, at):
    """回归：这次只加「证不出来」的闸门，不放宽任何原有判据。

    soft_limited 等状态在改动前就是可售的（软限流不是死号）；这里逐条
    钉住，避免新名单顺手改掉商业行为。
    """
    with clock.frozen(at):
        add_account(db)
        _health(db, state, at)
        assert db.read_now(lambda c: serviceability.get_on(c, "acc-1", at=at)) is not None
