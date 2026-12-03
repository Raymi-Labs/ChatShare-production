"""闸口的规则层测试。不需要上游。"""
import asyncio

import pytest

from chatshare import clock, config
from chatshare.errors import AccountUnavailable, Cooling
from chatshare.pool import accounts
from chatshare.upstream.gate import Gate, Outcome


def run(coro):
    return asyncio.run(coro)


def test_放行_正常账号(db, seed):
    account = seed()
    gate = Gate(db)
    lease = run(gate.acquire(account, "generate", user_id="u_1"))
    assert lease.account_id == account
    assert lease.egress_url.startswith("http")
    run(lease.release(Outcome("ok")))


def test_冷却中的号一律拒绝(db, seed):
    """包括健康检查自己——这是旧系统最大的错误来源。"""
    account = seed()
    gate = Gate(db)
    lease = run(gate.acquire(account, "generate"))
    run(lease.release(Outcome("rate_limited", retry_after=600)))

    with pytest.raises(Cooling) as exc:
        run(gate.acquire(account, "probe"))
    assert exc.value.retry_at > clock.now()
    assert "冷却中" in exc.value.reason


def test_冷却到期后放行(db, seed):
    account = seed()
    gate = Gate(db)
    lease = run(gate.acquire(account, "history"))
    run(lease.release(Outcome("rate_limited", retry_after=120)))

    with clock.frozen(clock.now() + config.settings.cooldown_429 + 1):
        lease2 = run(gate.acquire(account, "history"))
        run(lease2.release(Outcome("ok")))


def test_429不换出口(db, seed):
    """429 只影响账号，出口不变——旧系统会永久改绑出口，那是风控信号。"""
    account = seed(egress="g_aaa000000000000001", url="http://1.1.1.1:1080")
    gate = Gate(db)
    lease = run(gate.acquire(account, "history"))
    before = lease.egress_url
    run(lease.release(Outcome("rate_limited", retry_after=300)))

    with clock.frozen(clock.now() + config.settings.cooldown_429 + 1):
        lease2 = run(gate.acquire(account, "history"))
        assert lease2.egress_url == before


def test_每用户每号最多两条生成(db, seed):
    account = seed()
    gate = Gate(db)
    held = []
    for _ in range(2):
        held.append(run(gate.acquire(account, "generate", user_id="u_1")))

    with pytest.raises(Cooling, match="上限"):
        run(gate.acquire(account, "generate", user_id="u_1"))

    # 另一个用户不受影响
    other = run(gate.acquire(account, "generate", user_id="u_2"))
    run(other.release(Outcome("ok")))

    # 释放一条后本用户又能发
    run(held[0].release(Outcome("ok")))
    again = run(gate.acquire(account, "generate", user_id="u_1"))
    run(again.release(Outcome("ok")))


def test_故障账号不放行(db, seed):
    account = seed(status="fault")
    gate = Gate(db)
    with pytest.raises(AccountUnavailable):
        run(gate.acquire(account, "generate"))


def test_上游5xx不改账号状态(db, seed):
    """官方抖动不是这个号的错；判故障会让一次抖动把所有用户换一遍号。"""
    account = seed()
    gate = Gate(db)
    lease = run(gate.acquire(account, "generate"))
    run(lease.release(Outcome("upstream_error", status=503)))

    lease2 = run(gate.acquire(account, "generate"))
    run(lease2.release(Outcome("ok")))


def _downgrade_at(db, account):
    with db.read() as conn:
        return conn.execute("SELECT downgrade_at FROM state_cards WHERE account_id=?",
                            (account,)).fetchone()[0]


def test_生成被限流时升级时限短(db, seed):
    """生成被限流 = 用户当场发不出话，30 分钟不恢复就该换号。"""
    account = seed()
    gate = Gate(db)
    lease = run(gate.acquire(account, "generate"))
    run(lease.release(Outcome("rate_limited")))

    expected = clock.now() + config.settings.busy_upgrade_minutes * 60
    assert _downgrade_at(db, account) == expected


def test_历史被限流时升级时限长(db, seed):
    """历史被限流 = 用户还能聊，可以等更久。"""
    account = seed()
    gate = Gate(db)
    lease = run(gate.acquire(account, "history"))
    run(lease.release(Outcome("rate_limited")))

    expected = clock.now() + config.settings.busy_upgrade_hours * 3600
    assert _downgrade_at(db, account) == expected


def test_反复429不会重置升级时限(db, seed):
    """计时从第一次进入繁忙起算；每来一个 429 就重置的话，持续被限流的号永远等不到升级。"""
    account = seed()
    gate = Gate(db)
    lease = run(gate.acquire(account, "generate"))
    run(lease.release(Outcome("rate_limited")))
    first = _downgrade_at(db, account)

    with clock.frozen(clock.now() + config.settings.cooldown_429 + 1):
        lease2 = run(gate.acquire(account, "generate"))
        run(lease2.release(Outcome("rate_limited")))
        assert _downgrade_at(db, account) == first


def test_未汇报结果按网络异常记账(db, seed):
    """不许把「不知道结果」写成成功。"""
    account = seed()
    gate = Gate(db)

    async def flow():
        async with gate.use(account, "generate"):
            pass  # 不汇报

    run(flow())
    with db.read() as conn:
        verdicts = [r[0] for r in conn.execute(
            "SELECT verdict FROM health_events WHERE account_id=?", (account,))]
    assert verdicts == ["network_error"]


def test_凭据出现在租约里但不进打印形式(db, seed):
    """出网要用的一切由闸口一次读完：状态、出口、指纹、凭据。

    以前凭据是三个地方各自去读 `account_credentials` 的，同一段口径写三遍。
    搬进租约的同时必须钉住一件事：**租约的打印形式里不能出现凭据**——
    dataclass 默认会把字段值打出来，而这个字段是账号的登录令牌，
    一旦它出现在任何一条日志或异常信息里，就等于把号交出去了。
    """
    import dataclasses

    from chatshare.pool import accounts
    account = seed()
    run(accounts.put_credential(db, account, "sess", "SUPER-SECRET-SESSION"))

    lease = run(Gate(db).acquire(account, "generate"))

    assert lease.credential("sess") == "SUPER-SECRET-SESSION"
    assert "SUPER-SECRET-SESSION" not in repr(lease)
    assert "SUPER-SECRET-SESSION" not in str(lease)
    field = next(f for f in dataclasses.fields(lease) if f.name == "credentials")
    assert field.repr is False


def test_没有凭据时如实抛而不是给空串(db, seed):
    """空串会让上游回 401，看起来像「这个号被限制」；而这其实是「我们没有它的凭据」。
    两件事的处置完全不同，所以要在这里就分清楚。"""
    lease = run(Gate(db).acquire(seed(), "generate"))
    with pytest.raises(AccountUnavailable, match="没有可用的上游凭据"):
        lease.credential("sess")


# ---------------------------------------------------------------- 访问保护


def test_出口不健康时成功之后要歇一会儿(db, seed):
    """**正常聊天不拦，出问题才拦。**

    判据是「这个号有没有压力」——它所在的出口还健不健康。出口吃过挑战就会被降级，
    从那一刻起这个号上的请求要放慢；出口恢复，节奏自动解除。

    无条件限速会把「发一句、等回复、再发一句」也拦下来，而 v1 的总开关
    `ENABLE_ANTIBAN` 在生产上正是 **false**——它文档里的目标是「正常聊天快，异常不扩散」。
    """
    account = seed("a_paced0000000000001", url="http://127.0.0.1:1080")
    gate = Gate(db)
    with db.write() as conn:
        conn.execute("UPDATE egress SET state='degraded' WHERE egress_id="
                     "(SELECT egress_id FROM accounts WHERE account_id=?)", (account,))

    lease = run(gate.acquire(account, "generate", user_id="u_1"))
    run(lease.release(Outcome("ok")))

    with pytest.raises(Cooling):
        run(gate.acquire(account, "generate", user_id="u_2"))


def test_出口健康就不设节奏(db, seed):
    account = seed("a_fast0000000000001")
    gate = Gate(db)
    lease = run(gate.acquire(account, "generate", user_id="u_1"))
    run(lease.release(Outcome("ok")))

    # 立刻就能再发：正常聊天不该被限速
    again = run(gate.acquire(account, "generate", user_id="u_1"))
    run(again.release(Outcome("ok")))


def test_探活与历史读取不占用聊天的节奏(db, seed):
    """后台任务不该在用户想说话的那一刻把号锁住。"""
    account = seed("a_probe0000000000001", url="http://127.0.0.1:1080")
    gate = Gate(db)
    with db.write() as conn:
        conn.execute("UPDATE egress SET state='degraded' WHERE egress_id="
                     "(SELECT egress_id FROM accounts WHERE account_id=?)", (account,))

    lease = run(gate.acquire(account, "probe"))
    run(lease.release(Outcome("ok")))

    # 探活成功没有设节奏，用户立刻还能发
    run(gate.acquire(account, "generate", user_id="u_1"))


def test_人机挑战的冷却比限流长得多(db, seed):
    """挑战是「这台机器不像人」，认的是出口 IP；按 429 那个尺度退避等于
    冷却刚过就再撞一次，把 IP 越撞越黑。v1 的 `CIRCUIT_403_COOLDOWN` 是 1 小时。"""
    account = seed("a_chal00000000000001")
    gate = Gate(db)
    lease = run(gate.acquire(account, "generate", user_id="u_1"))
    run(lease.release(Outcome("challenge", detail="cf-mitigated: challenge")))

    card = run(accounts.health_of(db, account))
    wait = card.cooldown_until - clock.now()
    assert wait >= config.settings.challenge_cooldown
    assert config.settings.challenge_cooldown > config.settings.cooldown_429
