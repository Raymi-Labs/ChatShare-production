"""出口活性：主动探测与「按证据降级」。

这一层存在的理由只有一句话：**出口的 state 以前没有任何东西在维护**。
实测 18 个出口里 3 个连不上，而 18 个全写着 healthy——新用户被分配到死出口上，
一打开聊天页就是 403。
"""
import asyncio

import pytest

from chatshare import clock, config
from chatshare.pool import egress, egress_health
from chatshare.upstream import client

NOW = 1_790_000_000


def run(coro):
    return asyncio.run(coro)


def _egress(db, egress_id="g_1", url="http://127.0.0.1:1080", state="healthy"):
    with db.write() as conn:
        conn.execute("INSERT OR REPLACE INTO egress(egress_id, url, label, max_accounts, state)"
                     " VALUES (?,?,?,3,?)", (egress_id, url, "测试出口", state))
    return egress_id


def _account(db, account_id, egress_id):
    with db.write() as conn:
        conn.execute("INSERT OR REPLACE INTO accounts(account_id, plan_type, status, egress_id,"
                     " fingerprint, created_at) VALUES (?,?,?,?,?,?)",
                     (account_id, "plus", "normal", egress_id, '{"user-agent":"t"}', NOW))
        conn.execute("INSERT OR REPLACE INTO state_cards(account_id, status, reason,"
                     " cooldown_until, since, downgrade_at, updated_at)"
                     " VALUES (?,?,?,0,?,0,?)", (account_id, "normal", "", NOW, NOW))
    return account_id


def _failing():
    async def probe(url):
        return False
    return probe


def _working():
    async def probe(url):
        return True
    return probe


def test_连续失败到阈值才降级(db):
    """一次抖动不该摘掉一个出口。"""
    egress_id = _egress(db)
    health = egress_health.EgressHealth()
    probe = _failing()

    run(health.tick(db, probe=probe, at=NOW))
    assert run(egress.get(db, egress_id)).state == "healthy", "第一次失败不算"

    run(health.tick(db, probe=probe, at=NOW + 60))
    assert run(egress.get(db, egress_id)).state == "healthy", "第二次也不算"

    run(health.tick(db, probe=probe, at=NOW + 120))
    assert run(egress.get(db, egress_id)).state == "degraded", "第三次降级"


def test_中间成功过就从头计数(db):
    """「连续失败」是连击语义，不是时间窗口。"""
    egress_id = _egress(db)
    health = egress_health.EgressHealth()

    run(health.tick(db, probe=_failing(), at=NOW))
    run(health.tick(db, probe=_failing(), at=NOW + 60))
    run(health.tick(db, probe=_working(), at=NOW + 120))     # 一次成功清零
    run(health.tick(db, probe=_failing(), at=NOW + 180))

    assert run(egress.get(db, egress_id)).state == "healthy"


def test_恢复要持续成功满一个冷却窗(db):
    """**降级要快、恢复要稳。** 一次成功就放行等于没冷却。

    探测按 `egress_probe_seconds` 采样（生产里 60 秒一次），所以这里也按那个节奏走——
    隔两秒再探一次是不成立的，那一轮根本不到点。
    """
    egress_id = _egress(db, state="degraded")
    health = egress_health.EgressHealth()
    window = config.settings.egress_recover_seconds
    step = config.settings.egress_probe_seconds

    # 第一次成功开始计时，但窗口没满之前不许放回健康
    at = NOW
    run(health.tick(db, probe=_working(), at=at))
    assert run(egress.get(db, egress_id)).state == "degraded", "刚成功一次不算恢复"

    while at + step < NOW + window:
        at += step
        run(health.tick(db, probe=_working(), at=at))
        assert run(egress.get(db, egress_id)).state == "degraded", f"{at - NOW} 秒时还不该恢复"

    # 越过窗口之后的第一次探测才放行
    run(health.tick(db, probe=_working(), at=at + step))
    assert at + step - NOW >= window
    assert run(egress.get(db, egress_id)).state == "healthy"


def test_恢复窗内失败就从头计时(db):
    egress_id = _egress(db, state="degraded")
    health = egress_health.EgressHealth()
    window = config.settings.egress_recover_seconds

    run(health.tick(db, probe=_working(), at=NOW))
    run(health.tick(db, probe=_failing(), at=NOW + window - 1))     # 窗内失败
    run(health.tick(db, probe=_working(), at=NOW + window + 1))

    assert run(egress.get(db, egress_id)).state == "degraded", "重新计时，还没满窗"


def test_一直失败到阈值判彻底不通(db):
    egress_id = _egress(db)
    health = egress_health.EgressHealth()
    for step in range(egress_health.DOWN_AFTER):
        run(health.tick(db, probe=_failing(), at=NOW + step * 60))
    assert run(egress.get(db, egress_id)).state == "down"


def test_吃了挑战的出口按证据降级(db):
    """**挑战是 IP 级的**：同一个出口上最多 3 个号，一个号吃挑战，
    另外两个也在同一个火里。v1 把这叫「整桶降级」。"""
    egress_id = _egress(db)
    account = _account(db, "a_1", egress_id)
    with db.write() as conn:
        conn.execute("INSERT INTO health_events(account_id, kind, verdict, detail, at)"
                     " VALUES (?,?,?,?,?)", (account, "history", "challenge", "人机挑战", NOW))

    assert run(egress_health.degrade_challenged(db, at=NOW + 10)) == [egress_id]
    assert run(egress.get(db, egress_id)).state == "degraded"


def test_超出观察窗的挑战不再降级(db):
    egress_id = _egress(db)
    account = _account(db, "a_1", egress_id)
    old = NOW - egress_health.CHALLENGE_WINDOW - 1
    with db.write() as conn:
        conn.execute("INSERT INTO health_events(account_id, kind, verdict, detail, at)"
                     " VALUES (?,?,?,?,?)", (account, "history", "challenge", "人机挑战", old))

    assert run(egress_health.degrade_challenged(db, at=NOW)) == []
    assert run(egress.get(db, egress_id)).state == "healthy"


def test_降级不会被一次挑战从down抬回来(db):
    """`down` 是更重的结论，不该被一次挑战抬轻。"""
    egress_id = _egress(db, state="down")
    account = _account(db, "a_1", egress_id)
    with db.write() as conn:
        conn.execute("INSERT INTO health_events(account_id, kind, verdict, detail, at)"
                     " VALUES (?,?,?,?,?)", (account, "history", "challenge", "人机挑战", NOW))

    run(egress_health.degrade_challenged(db, at=NOW))
    assert run(egress.get(db, egress_id)).state == "down"


def test_探测打的是最便宜的地址():
    """探测本身不该在账号历史上留痕，也不该消耗任何额度。"""
    assert client.EGRESS_PROBE_URL.endswith((".ico", ".txt", ".png"))
    assert "/backend-api/" not in client.EGRESS_PROBE_URL
