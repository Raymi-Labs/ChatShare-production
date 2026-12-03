"""号池健康的判定与调度。

这一份**不碰网络**：镜像怎么回答是 `mirror/tests/test_probe.py` 的事，
这里只测「拿到了那些回答之后，判成什么、什么时候再探、记成什么」。

判据本身来自实测（见 `health.py` 模块文档），所以每一条都有理由：
  * 页面匿名 + API 200 = 会话还在，只是文档被降级（软限流）；
  * 页面匿名 + API 401/403 = 会话真的没了；
  * 页面是登录态 = 这个号在服务乘客，API 那一发是另一回事。
"""
from __future__ import annotations

import logging

import pytest

from carpool import accounts, clock, health, public_breaker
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
    later = at + health.DAY_INTERVAL + health.JITTER + clock.MINUTE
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
    from carpool import admin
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


# ---------------------------------------------------------------- P0.4 只读期


def test_默认允许写健康表(db, at, monkeypatch):
    """未设置写入开关 = 允许写，保持部署前行为。"""
    monkeypatch.delenv(health.ACCOUNT_HEALTH_WRITE_ALLOW_ENV, raising=False)
    add_account(db, "acc-1")
    state = db.write_now(lambda c: health.record_on(c, "acc-1", _probe(), at))
    assert state == "ok"
    assert db.read_now(lambda c: c.execute(
        "SELECT state FROM account_health WHERE account_id='acc-1'"
    ).fetchone()[0]) == "ok"


def test_显式只读时拒绝写健康表并留下明确日志(db, at, monkeypatch, caplog):
    """显式关闭写入时 `record_on` / `record_probe_failed` 都必须不落库。"""
    add_account(db, "acc-1")
    db.write_now(lambda c: health.record_on(c, "acc-1", _probe(), at))
    before = db.read_now(lambda c: dict(c.execute(
        "SELECT state, checked_at FROM account_health WHERE account_id='acc-1'"
    ).fetchone()))

    monkeypatch.setenv(health.ACCOUNT_HEALTH_WRITE_ALLOW_ENV, "0")
    with caplog.at_level(logging.WARNING, logger="carpool.health"):
        state = db.write_now(lambda c: health.record_on(
            c, "acc-1", _probe(signed=False, api=401), at + clock.MINUTE))
        db.write_now(lambda c: health.record_probe_failed(
            c, "acc-1", "镜像不可达", at + 2 * clock.MINUTE))

    assert state == health.READ_ONLY
    after = db.read_now(lambda c: dict(c.execute(
        "SELECT state, checked_at FROM account_health WHERE account_id='acc-1'"
    ).fetchone()))
    assert after == before, "只读期不能改状态或观测时间"
    assert db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM account_health_events WHERE account_id='acc-1'"
    ).fetchone()[0]) == 1, "只读期不能追加历史事件"
    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert all("只读期" in message and health.ACCOUNT_HEALTH_WRITE_ALLOW_ENV in message
               for message in warnings)


def test_只读期不改读取路径_健康页和准入仍读旧数据(db, at, monkeypatch):
    """P0.4 的中间态：数据停更，但目录/准入/展示照旧读它。"""
    add_account(db, "acc-1")
    db.write_now(lambda c: health.record_on(
        c, "acc-1", _probe(signed=False, api=401), at))

    monkeypatch.setenv(health.ACCOUNT_HEALTH_WRITE_ALLOW_ENV, "0")

    rows = db.read_now(lambda c: health.rows_on(c))
    row = next(r for r in rows if r["account_id"] == "acc-1")
    assert row["state"] == "session_dead"
    assert db.read_now(lambda c: health.counts_on(c)) == {"session_dead": 1}
    assert health.state_of(row, at) == "session_dead"
    assert [e["state"] for e in db.read_now(lambda c: health.events_on(c, "acc-1"))] \
        == ["session_dead"]
    # 准入侧（公益的 held_out_on）仍然把旧的 session_dead 当作隔离依据。
    assert db.read_now(lambda c: public_breaker.held_out_on(c)) == {"acc-1"}


# ---------------------------------------------------------------- Free 与 401
# 这两组判据修正的是公益站已经存在的两条误判：
#   * Free 号过不了 plus/pro 的套餐验证，被判成会话失效；
#   * 没带 Bearer 的 401 被改写成会话失效，而它只说明「这次没拿令牌」。


def _free_probe(**extra) -> dict:
    """Free 号在当前镜像下的正常形态。

    套餐检查只认 plus/pro，所以 Free 号的 `identity_verified` 永远是 False；
    身份与套餐两条事实则分别是 verified / not_paid（见 `health._free_ok`）。
    """
    base = dict(signed=True, identity_verified=False,
                identity_state="verified", tier_state="not_paid")
    base.update(extra)
    return _probe(**base)


def test_free正常形态判正常_不是死号也不是结论不明():
    state, detail = health.classify(_free_probe(bearer=True), tier="free")
    assert state == "ok", detail
    # `bearer` 缺失（本次改动前镜像不返回它）不改变这条结论：身份与套餐
    # 两条事实已经能把「正常 Free」和「没通过验证」分开。
    assert health.classify(_free_probe(), tier="free")[0] == "ok"


def test_free正常形态落库也是ok(db, at):
    add_account(db, "acc-free", tier="free")
    state = db.write_now(lambda c: health.record_on(
        c, "acc-free", _free_probe(), at))
    assert state == "ok"
    row = db.read_now(lambda c: c.execute(
        "SELECT state, consecutive_bad FROM account_health"
        " WHERE account_id='acc-free'").fetchone())
    assert row["state"] == "ok" and row["consecutive_bad"] == 0


@pytest.mark.parametrize("tier,extra", [
    # 库里的档位不是 free：一条记成付费档的号上游掉成免费档，是要人看的掉档。
    ("plus", {}),
    ("pro", {}),
    # 套餐检查没有明确说「免费档」：不知道不能当 Free。
    ("free", {"tier_state": "plan_unknown"}),
    ("free", {"tier_state": "account_missing"}),
    ("free", {"tier_state": "schema_unknown"}),
    ("free", {"tier_state": "unverified"}),
    # 身份没有认出来：匿名 / 别人的账号都不算这个号。
    ("free", {"identity_state": "anonymous"}),
    ("free", {"identity_state": "account_mismatch"}),
    ("free", {"identity_state": "identity_missing"}),
])
def test_没通过套餐检查不等于Free(tier, extra):
    """判据要窄：只有身份与套餐两条事实都对得上，且库里档位是 free，才放行。"""
    assert health.classify(_free_probe(bearer=True, **extra), tier=tier)[0] != "ok"


def test_bearer缺失时身份未通过的结论与改动前一致():
    """老镜像不返回 `bearer`（None）：身份没通过仍然是「结论不明」，不是死号。"""
    probe = _probe(signed=True, identity_verified=False,
                   identity_state="identity_missing", tier_state="unverified")
    state, detail = health.classify(probe, tier="plus")
    assert state == "probe_failed" and "结论不明" in detail
    # 连 identity_state/tier_state 都没有的更老镜像：同一个结论。
    assert health.classify(
        _probe(signed=True, identity_verified=False), tier="plus")[0] == "probe_failed"


def test_带bearer的401才判会话失效(db, at):
    add_account(db, "acc-1")
    state = db.write_now(lambda c: health.record_on(
        c, "acc-1", _probe(signed=True, api=401, bearer=True), at,
        hold_api_401=True))
    assert state == "session_dead"


@pytest.mark.parametrize("bearer", [False, None])
def test_没带bearer的401只是结论不明_不判死(db, at, bearer):
    """没带令牌的 401 是「我们没问对」，不是号的会话没了。"""
    add_account(db, "acc-1")
    probe = _probe(signed=True, api=401)
    if bearer is not None:
        probe["bearer"] = bearer

    state = db.write_now(lambda c: health.record_on(
        c, "acc-1", probe, at, hold_api_401=True))
    assert state == "api_mismatch", "没带 Bearer 的 401 不能判成 session_dead"
    row = db.read_now(lambda c: c.execute(
        "SELECT state, detail FROM account_health WHERE account_id='acc-1'"
    ).fetchone())
    assert row["state"] == "api_mismatch" and "结论不明" in row["detail"]

    # 同一条观察连探两次也不能靠历史行把自己升级成死号。
    again = db.write_now(lambda c: health.record_on(
        c, "acc-1", probe, at + clock.MINUTE, hold_api_401=True))
    assert again == "api_mismatch"


@pytest.mark.parametrize("tier,plan", [("plus", "plus"), ("pro", "pro")])
def test_付费档正常形态逐条回归(tier, plan):
    """改动前后 Plus/Pro 的正常形态都必须仍然是 ok。"""
    assert health.classify(
        _probe(identity_verified=True, plan_type=plan, bearer=True),
        tier=tier)[0] == "ok"
