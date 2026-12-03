"""号池健康的判定与调度。

这一份**不碰网络**：镜像怎么回答是 `mirror/tests/test_probe.py` 的事，
这里只测「拿到了那些回答之后，判成什么、什么时候再探、记成什么」。

判据本身来自实测（见 `health.py` 模块文档），所以每一条都有理由：
  * 页面匿名 + API 200 = 会话还在，只是文档被降级（软限流）；
  * 页面匿名 + API 401/403 = 会话真的没了；
  * 页面是登录态 = 这个号在服务乘客，API 那一发是另一回事。
"""
from __future__ import annotations

import pytest
from mirror_control import accounts, clock, health

from tests.conftest import add_account

DAY = clock.HOUR * 24


def _probe(page: int = 200, api: int = 200, signed: bool = True, **extra) -> dict:
    # The approved exit of `add_account`'s verified fixture; a probe from any
    # other address is a drift observation, which is exactly what the drift
    # tests below override on purpose.
    base = {"account_id": "acc-1", "page": page, "api": api,
            "signed_in": signed, "challenge": False, "exit_ip": "192.0.2.1",
            "error": "", "bytes": 600_000}
    base.update(extra)
    return base


def _with_cred(db, account_id: str = "acc-1") -> None:
    db.write_now(lambda c: accounts.put_credentials_on(
        c, account_id, session_token="st", user_agent="UA"))


# ---------------------------------------------------------------- 判定


def test_页面有账号数据就是正常():
    assert health.classify(_probe())[0] == "ok"


def test_unverified_plan_not_reported_as_dead_session():
    state, detail = health.classify(_probe(identity_verified=False,
        identity_state='verified', tier_state='account_missing'))
    assert state == 'api_mismatch'
    assert 'account_missing' in detail


def test_confirmed_anonymous_identity_is_dead_session():
    state, detail = health.classify(_probe(identity_verified=False,
        identity_state='anonymous', tier_state='account_missing'))
    assert state == 'session_dead'


def test_record_persists_bounded_probe_diagnostics(db, at):
    add_account(db, 'acc-1')
    db.write_now(lambda c: health.record_on(c, 'acc-1', _probe(identity_verified=False,
        identity_state='verified', tier_state='account_missing', plan_type=''), at))
    row = db.read_now(lambda c: c.execute('select * from account_health').fetchone())
    assert row['identity_state'] == 'verified'
    assert row['tier_state'] == 'account_missing'


def test_页面匿名但_API_还活着_先判软限流_不是会话失效():
    """这一条是整块里最贵的误判：把软限流当成死号停掉。"""
    state, _ = health.classify(_probe(signed=False, api=200), previous_bad=0)
    assert state == "soft_limited"
    state, _ = health.classify(_probe(signed=False, api=200), previous_bad=1)
    assert state == "soft_limited", "第二次仍然只是「先看看」"


def test_连续三次匿名才判匿名凭据():
    state, _ = health.classify(_probe(signed=False, api=200), previous_bad=2)
    assert state == "anonymous_credential"


def test_页面匿名且_API_拒绝才是会话失效():
    assert health.classify(_probe(signed=False, api=401))[0] == "session_dead"
    assert health.classify(_probe(signed=False, api=403))[0] == "session_dead"


def test_页面登录态而_API_拒绝_是两套东西不一致():
    assert health.classify(_probe(signed=True, api=401))[0] == "api_mismatch"


def test_挑战页优先于所有别的结论():
    """一份 403 挑战页里当然没有账号数据——但那不是「会话没了」。"""
    got = health.classify(_probe(page=403, api=403, signed=False, challenge=True))[0]
    assert got == "cf_challenge"


def test_限流单独一类():
    assert health.classify(_probe(page=429))[0] == "rate_limited"
    assert health.classify(_probe(api=429))[0] == "rate_limited"


def test_传输失败是出口的事():
    state, detail = health.classify(_probe(page=0, api=0, signed=False,
                                           error="ProxyError: refused"))
    assert state == "unreachable" and "ProxyError" in detail


def test_上游_5xx_是平台的事():
    assert health.classify(_probe(page=502, api=502, signed=False))[0] \
        == "upstream_error"


def test_镜像说池子里没有这个号():
    assert health.classify({"state": "absent"})[0] == "absent"


def test_页面登录态但_API_没答不算健康():
    """页面登录只证明那一发文档拿到了账号数据；API 没答不能把号标成绿色。"""
    assert health.classify(_probe(signed=True, api=0))[0] == "upstream_error"
    assert health.classify(_probe(signed=True, api=500))[0] == "upstream_error"


def test_出口漂移不覆盖更严重的结论(db, at):
    """挑战/会话失效比漂移更严重；漂移只能附加说明，不能改状态。"""
    egress_id = _with_egress(db, "203.0.113.7")
    add_account(db, "acc-1", egress_id=egress_id)
    _with_cred(db)
    state = db.write_now(lambda c: health.record_on(
        c, "acc-1", _probe(page=403, api=403, signed=False, challenge=True,
                          exit_ip="198.51.100.9"), at))
    assert state == "cf_challenge"
    row = db.read_now(lambda c: c.execute(
        "SELECT state, detail FROM account_health WHERE account_id='acc-1'"
    ).fetchone())
    assert row["state"] == "cf_challenge"
    assert "198.51.100.9" in row["detail"], "漂移仍然要写进详情"


# ---------------------------------------------------------------- 调度


def test_白天两小时_夜里六小时(at):
    # at = 2026-01-01 00:00 UTC = 北京时间 08:00
    assert health.interval_at(at) == health.DAY_INTERVAL
    night = at - 8 * clock.HOUR          # 北京时间 00:00
    assert health.interval_at(night) == health.NIGHT_INTERVAL
    assert health.interval_at(at + 10 * clock.HOUR) == health.DAY_INTERVAL


def test_只有有凭据的在用号会被挑出来(db, at):
    add_account(db, "acc-1")
    add_account(db, "acc-2")
    add_account(db, "acc-3", status="paused")
    _with_cred(db, "acc-1")
    _with_cred(db, "acc-2")
    _with_cred(db, "acc-3")

    assert db.read_now(lambda c: health.due_on(c, at)) == ["acc-1", "acc-2"]

    db.write_now(lambda c: c.execute(
        "DELETE FROM account_credentials WHERE account_id='acc-2'"))
    assert db.read_now(lambda c: health.due_on(c, at)) == ["acc-1"]


def test_刚探过的不会再被挑出来(db, at):
    add_account(db, "acc-1")
    _with_cred(db)
    db.write_now(lambda c: health.record_on(c, "acc-1", _probe(), at))

    assert db.read_now(lambda c: health.due_on(c, at + clock.MINUTE)) == []
    # later must satisfy both: next_due_at <= later AND checked_at <= later - MIN_GAP.
    # next_due_at = at + DAY_INTERVAL + jitter(acc-1); checked_at = at.
    # Take the larger of the two lower bounds so both conditions hold simultaneously.
    later = at + max(health.DAY_INTERVAL + health.JITTER, health.MIN_GAP) + clock.MINUTE
    assert db.read_now(lambda c: health.due_on(c, later)) == ["acc-1"]


def test_每号有固定抖动_所有号不会同一分钟出网(at):
    offsets = {health._jitter(f"acc-{index}") for index in range(20)}
    assert len(offsets) > 1, "所有号同一时刻到期，在出口那边看起来像一次扫描"
    assert 0 <= min(offsets) < max(offsets) < health.JITTER


# ---------------------------------------------------------------- 记录


def test_记一次会累计坏计数_正常了就清零(db, at):
    add_account(db, "acc-1")
    _with_cred(db)

    for step in range(3):
        db.write_now(lambda c, s=step: health.record_on(
            c, "acc-1", _probe(signed=False, api=401), at + s))
    row = db.read_now(lambda c: c.execute(
        "SELECT * FROM account_health WHERE account_id='acc-1'").fetchone())
    assert row["state"] == "session_dead" and row["consecutive_bad"] == 3

    db.write_now(lambda c: health.record_on(c, "acc-1", _probe(), at + 10))
    row = db.read_now(lambda c: c.execute(
        "SELECT * FROM account_health WHERE account_id='acc-1'").fetchone())
    assert row["state"] == "ok" and row["consecutive_bad"] == 0
    assert row["last_ok_at"] == at + 10


def test_历史每次都记(db, at):
    add_account(db, "acc-1")
    _with_cred(db)
    for step in range(2):
        db.write_now(lambda c, s=step: health.record_on(
            c, "acc-1", _probe(signed=False, api=200), at + s))
    events = db.read_now(lambda c: health.events_on(c, "acc-1"))
    assert [event["state"] for event in events] == ["soft_limited", "soft_limited"]


def test_探活失败更新观测状态但不加账号坏计数(db, at):
    add_account(db, "acc-1")
    _with_cred(db)
    db.write_now(lambda c: health.record_on(c, "acc-1", _probe(), at))
    db.write_now(lambda c: health.record_probe_failed(
        c, "acc-1", "镜像不可达", at + clock.MINUTE))

    row = db.read_now(lambda c: c.execute(
        "SELECT * FROM account_health WHERE account_id='acc-1'").fetchone())
    assert row["state"] == "probe_failed"
    assert row["checked_at"] == at + clock.MINUTE
    assert row["consecutive_bad"] == 0
    assert row["next_due_at"] == at + clock.MINUTE + health.RETRY_AFTER
    assert "镜像不可达" in row["detail"]


def test_没测过不等于正常():
    assert health.state_of({"state": None, "checked_at": 0}, at=100) == "unchecked"
    assert health.tone("unchecked") == "warn"


def test_状态过期会被算成_stale():
    row = {"state": "ok", "checked_at": 100, "next_due_at": 200}
    now = 200 + health.DAY_INTERVAL + health.JITTER
    assert health.state_of(row, now) == "stale"


def test_健康页只列在用的号(db, at):
    """停用的号不进这一页：上线第一页实测，27 行「还没检查过」（全是停用的
    免费号）把两个真正软限流的号压到了下面。"""
    add_account(db, "acc-live")
    add_account(db, "acc-paused", status="paused")
    add_account(db, "acc-off", status="off")

    rows = db.read_now(lambda c: health.rows_on(c))
    assert [row["account_id"] for row in rows] == ["acc-live"]
    assert db.read_now(lambda c: health.counts_on(c)) == {"unchecked": 1}


def test_历史只留三十天(db, at):
    add_account(db, "acc-1")
    _with_cred(db)
    db.write_now(lambda c: health.record_on(c, "acc-1", _probe(), at - 40 * DAY))
    db.write_now(lambda c: health.record_on(c, "acc-1", _probe(), at))

    removed = db.write_now(lambda c: health.purge_events_on(c, at))
    assert removed == 1
    assert len(db.read_now(lambda c: health.events_on(c, "acc-1"))) == 1


def _with_egress(db, exit_ip: str) -> str:
    from mirror_control import admin
    egress_id = db.write_now(lambda c: admin.add_egress_on(
        c, "socks5://127.0.0.1:1080", "", 3, "test", 1))
    db.write_now(lambda c: c.execute(
        "UPDATE egress SET exit_ip=?, timezone='Asia/Tokyo' WHERE egress_id=?",
        (exit_ip, egress_id)))
    return egress_id


def test_出口漂移只标红_不停服(db, at):
    """身份统一的硬不变式：一个槽位、一个固定 IP、一个固定账号。

    实测出口与建档时不一致 → 状态 `egress_drift`、健康页染红；但它**不是**
    一个停服动作：记录本身不影响服务（用户明确要求只标红，由人处理）。
    """
    egress_id = _with_egress(db, "203.0.113.7")
    add_account(db, "acc-1", egress_id=egress_id)
    _with_cred(db)

    state = db.write_now(lambda c: health.record_on(
        c, "acc-1", _probe(exit_ip="198.51.100.9"), at))
    assert state == "egress_drift"
    row = db.read_now(lambda c: c.execute(
        "SELECT state, detail FROM account_health WHERE account_id='acc-1'"
    ).fetchone())
    assert row["state"] == "egress_drift"
    assert "198.51.100.9" in row["detail"] and "203.0.113.7" in row["detail"]
    assert health.tone("egress_drift") == "bad"
    # 号本身还在用；这一页的结论不改变服务。
    assert db.read_now(lambda c: accounts.get_on(c, "acc-1"))["status"] == "active"


def test_出口一致时还是正常(db, at):
    egress_id = _with_egress(db, "203.0.113.7")
    add_account(db, "acc-1", egress_id=egress_id)
    _with_cred(db)
    assert db.write_now(lambda c: health.record_on(
        c, "acc-1", _probe(exit_ip="203.0.113.7"), at)) == "ok"


@pytest.mark.parametrize('stage', ['bootstrap', 'page', 'token', 'identity', 'plan', 'egress'])
def test_partial_probe_timeout_does_not_prove_dead_session(stage):
    state, detail = health.classify({'probe_timeout': True, 'probe_stage': stage,
        'page': 200, 'api': 200, 'signed_in': False, 'identity_verified': False})
    assert state == 'probe_failed'
    assert stage in detail


def test_probe_timeout_stage_is_allowlisted():
    state, detail = health.classify({'probe_timeout': True, 'probe_stage': 'PRIVATE_SECRET'})
    assert state == 'probe_failed'
    assert 'PRIVATE_SECRET' not in detail
