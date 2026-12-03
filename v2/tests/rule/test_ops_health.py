"""健康三态运维面的测试（方案 4.3–4.6、PRD 08 Q70）。

状态的**判定与写入**不在这里测——那是闸口与池子的事（`tests/rule/test_gate.py`、
池子自己的测试）。这里测的是运维面的三件事：看得懂（统计）、说得清（证据）、
分得清责任（提示按真实原因写）。
"""
import asyncio

from chatshare import clock
from chatshare.ops import health
from chatshare.ops.health import ACCOUNT, NONE, SITE, UPSTREAM, AccountView
from chatshare.pool.health import Outage


def run(coro):
    return asyncio.run(coro)


def _evidence(db, account_id, kind, verdict, detail="", *, at=None):
    with db.write() as conn:
        conn.execute(
            "INSERT INTO health_events(account_id, kind, verdict, detail, at) VALUES (?,?,?,?,?)",
            (account_id, kind, verdict, detail, clock.now() if at is None else at))


def _seat(db, account_id, entitlement_id="e_1", user_id="u_1", *, state="active"):
    with db.write() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users(user_id, email, password_hash, created_at)"
            " VALUES (?,?,?,?)", (user_id, f"{user_id}@x.c", "x", clock.now()))
        conn.execute(
            "INSERT OR IGNORE INTO entitlements(entitlement_id, user_id, tier, vehicle, starts_at,"
            " ends_at, retained_until, state, created_at) VALUES (?,?,'plus',1,?,?,0,'active',?)",
            (entitlement_id, user_id, clock.now(), clock.now() + 86400, clock.now()))
        conn.execute(
            "INSERT INTO seats(entitlement_id, account_id, state, reason, assigned_at)"
            " VALUES (?,?,?,'assign',?)", (entitlement_id, account_id, state, clock.now()))


def _trial(db, account_id, user_id="u_t"):
    with db.write() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users(user_id, email, password_hash, created_at)"
            " VALUES (?,?,?,?)", (user_id, f"{user_id}@x.c", "x", clock.now()))
        conn.execute(
            "INSERT INTO trial_mounts(user_id, account_id, state, mounted_at) VALUES (?,?,'active',?)",
            (user_id, account_id, clock.now()))


# ---------------------------------------------------------------- 看得懂


def test_三态统计按状态卡分组(db, seed):
    seed("a_normal", status="normal")
    seed("a_busy", status="busy")
    seed("a_fault1", status="fault")
    seed("a_fault2", status="fault")

    rows = {row.status: row for row in run(health.fleet(db))}
    assert [row.accounts for row in rows.values()] == [1, 1, 2]
    assert list(rows) == ["normal", "busy", "fault"]


def test_停用的号不算在车队里(db, seed):
    """已经下线的号不占三态里的任何一态——三态统计是「在跑的车队」」。"""
    account = seed("a_normal")
    seed("a_disabled")
    with db.write() as conn:
        conn.execute("UPDATE accounts SET status='disabled' WHERE account_id='a_disabled'")

    rows = {row.status: row for row in run(health.fleet(db))}
    assert rows["normal"].accounts == 1
    assert account == "a_normal"


def test_三态各影响多少乘客(db, seed):
    """后台首页要的是「各影响多少人」，不是「各有多少号」。"""
    seed("a_busy", status="busy")
    _seat(db, "a_busy", "e_1", "u_1")
    _seat(db, "a_busy", "e_2", "u_2")
    _trial(db, "a_busy", "u_t")

    rows = {row.status: row for row in run(health.fleet(db))}
    assert rows["busy"].passengers == 2
    assert rows["busy"].trials == 1
    assert rows["normal"].passengers == 0


def test_号的状态与证据能一条条看见(db, seed):
    """「这个号为什么是繁忙」必须能回答，靠的是状态卡 + 证据流水。"""
    account = seed("a_1", status="busy")
    _evidence(db, account, "generate", "rate_limited", "429")
    _evidence(db, account, "history", "ok")
    with db.write() as conn:
        conn.execute("UPDATE state_cards SET reason='上游限流', downgrade_at=? WHERE account_id=?",
                     (clock.now() + 1800, account))

    view = run(health.account_view(db, account))
    assert view.health == "busy"
    assert view.reason == "上游限流"
    assert view.downgrade_at == clock.now() + 1800
    assert [item.verdict for item in view.evidence] == ["ok", "rate_limited"]  # 新的在前


def test_没有状态卡的号查不出来(db, seed):
    import pytest
    from chatshare.errors import NotFound
    with pytest.raises(NotFound):
        run(health.account_view(db, "a_不存在"))


# ---------------------------------------------------------------- 说得清责任


def _view(**over) -> AccountView:
    base = dict(account_id="a_1", plan_type="plus", lifecycle="normal", health="fault",
                reason="上游限流", since=0, cooldown_until=0, downgrade_at=0, updated_at=0,
                egress_id="g_1", egress_state="healthy", passengers=0, trials=0)
    return AccountView(**{**base, **over})


def test_号自己坏了就说是号的问题():
    who = health.blame(_view(reason="上游限流"))
    assert who == ACCOUNT
    assert "账号" in health.notice(who)


def test_人工下线算本站的问题():
    """PRD Q70：本站的问题写成本站的问题，不能推给号。"""
    who = health.blame(_view(reason="人工下线：客服换号"))
    assert who == SITE
    assert "本站" in health.notice(who)


def test_已经停用的号算本站的问题():
    assert health.blame(_view(lifecycle="disabled")) == SITE


def test_出口不通算本站的问题():
    """出口不通是代理的问题，号本身没坏——按出口问题处理（PRD 判定表「出口」行）。"""
    assert health.blame(_view(egress_state="down")) == SITE


def test_官方全局故障时不把责任推给号():
    found = Outage(kind="probe", verdict="upstream_error", failed=12, observed=39)
    who = health.blame(_view(reason="上游 5xx"), found=found)
    assert who == UPSTREAM
    assert "官方" in health.notice(who)


def test_号是好的就没有责任归属():
    who = health.blame(_view(health="normal", reason=""))
    assert who == NONE
    assert health.notice(who) == ""


# ---------------------------------------------------------------- 全局故障


def test_同类失败够多才算全局故障(db, seed):
    """一次官方抖动不能让所有号一起被判故障——这是 30% 这条线的由来。"""
    for index in range(3):
        account = seed(f"a_{index}")
        _evidence(db, account, "generate", "upstream_error")

    found = run(health.outage(db))
    assert found is not None
    assert found.failed == 3 and found.observed == 3
    assert "3/3" in health.outage_line(found)


def test_只有一个号失败不算全局故障(db, seed):
    """分母不够就不算：1 个号失败凑出 100% 会把唯一那辆车永远钉在繁忙上。"""
    account = seed("a_1")
    _evidence(db, account, "generate", "upstream_error")

    assert run(health.outage(db)) is None
    assert health.outage_line(None) == ""


def test_十分钟以前的失败不算(db, seed):
    for index in range(3):
        account = seed(f"a_{index}")
        _evidence(db, account, "generate", "upstream_error", at=clock.now() - 11 * 60)

    assert run(health.outage(db)) is None
