"""健康检查：判定表、升级、探活、复查（方案 4.3 / 4.4，PRD 08 判定表）。"""
import asyncio

from chatshare import clock, config
from chatshare.errors import AccountMisconfigured
from chatshare.pool import accounts, health
from chatshare.upstream.gate import Gate, Outcome
from test_pool_fixtures import (
    NOW, card_of, lifecycle_of, make_account, ops_queue, rows,
)


def run(coro):
    return asyncio.run(coro)


def ok_facts(**overrides):
    base = dict(
        credential_ok=True,
        credential_rejected=False,
        identity_matches=True,
        plan_type="plus",
        subscription_ends_at=None,
        subscription_auto_renew=None,
        account_disabled=False,
        conversation_ok=True,
    )
    base.update(overrides)
    return health.Facts(**base)


class FakeChecks:
    """假的 upstream/client.py：记下池子问了什么，回答自己给。"""

    def __init__(self, *, facts=None, outcome=None, outcomes=None):
        self.facts = facts if facts is not None else ok_facts()
        self.outcome = outcome or Outcome("ok")
        self.outcomes = list(outcomes) if outcomes is not None else None
        self.probes = []
        self.full_checks = []

    async def probe(self, lease, *, temporary_chat, message):
        self.probes.append({"account_id": lease.account_id, "temporary_chat": temporary_chat,
                            "message": message, "egress_url": lease.egress_url})
        if self.outcomes is not None:
            return self.outcomes.pop(0)
        return self.outcome

    async def full_check(self, lease):
        self.full_checks.append(lease.account_id)
        return self.facts


def event(db, account_id, *, kind="generate", verdict="ok", at=NOW, detail=""):
    with db.write() as conn:
        conn.execute(
            "INSERT INTO health_events(account_id, kind, verdict, detail, at) VALUES (?,?,?,?,?)",
            (account_id, kind, verdict, detail, at),
        )


def checker(db, checks=None):
    return health.HealthChecker(db, Gate(db), checks or FakeChecks())


# ---------------------------------------------------------------- 判定表


def test_判定表_凭据续期暂时失败是繁忙():
    decision = health.judge(ok_facts(credential_ok=False), plan_type="plus", now=NOW)
    assert decision.state == "busy"
    assert "凭据" in decision.reason
    assert decision.cooldown == config.settings.cooldown_429


def test_判定表_续期明确被拒是故障():
    decision = health.judge(ok_facts(credential_ok=False, credential_rejected=True),
                            plan_type="plus", now=NOW)
    assert decision.state == "fault"
    assert decision.notify == "credential"


def test_判定表_身份不一致是故障加停用加通知():
    """安全事件：可能让用户看到别人的数据（PRD 判定表「身份」行）。"""
    decision = health.judge(ok_facts(identity_matches=False), plan_type="plus", now=NOW)
    assert decision.state == "fault" and decision.disable and decision.notify == "identity"


def test_判定表_明确停用是故障且理由带机器可读前缀():
    decision = health.judge(ok_facts(account_disabled=True), plan_type="plus", now=NOW)
    assert decision.state == "fault"
    assert decision.reason.startswith(health.BANNED_PREFIX)


def test_判定表_档位降为Free是故障():
    decision = health.judge(ok_facts(plan_type="free"), plan_type="plus", now=NOW)
    assert decision.state == "fault"
    assert "档位不一致" in decision.reason


def test_判定表_订阅七天内到期且不自动续订是繁忙():
    soon = health.judge(ok_facts(subscription_ends_at=NOW + 3 * 86400,
                                 subscription_auto_renew=False), plan_type="plus", now=NOW)
    assert soon.state == "busy"
    renewing = health.judge(ok_facts(subscription_ends_at=NOW + 3 * 86400,
                                     subscription_auto_renew=True), plan_type="plus", now=NOW)
    assert renewing.state == "normal"


def test_判定表_读不到的项不参与判定():
    """拿不到证据和证据说没事是两回事，但也不能凭「读不到」判号坏了。"""
    decision = health.judge(
        ok_facts(credential_ok=None, identity_matches=None, conversation_ok=None,
                 plan_type=None, account_disabled=None),
        plan_type="plus", now=NOW)
    assert decision.state == "normal"


def test_判定表_功能额度不进判定():
    """额度用完不改账号状态（PRD 判定表「功能额度」行）：Facts 里没有额度这回事。"""
    assert health.judge(ok_facts(), plan_type="plus", now=NOW).state == "normal"


# ---------------------------------------------------------------- 升级


def test_繁忙到期升级为故障(db):
    make_account(db, account_id="a_1", health="busy", since=NOW - 1800,
                 downgrade_at=NOW - 1)
    make_account(db, account_id="a_2", health="busy", since=NOW, downgrade_at=NOW + 600)

    upgraded = run(checker(db).upgrade_due(at=NOW))

    assert upgraded == ["a_1"]
    card = card_of(db, "a_1")
    assert card["status"] == "fault"
    assert "繁忙超时升级" in card["reason"]
    assert card_of(db, "a_2")["status"] == "busy"


def test_升级保留第一次用不了的时间(db):
    """补时从用户第一次无法使用算起（方案 4.6），不是从升级那一刻算。"""
    make_account(db, account_id="a_1", health="busy", since=NOW - 1800, downgrade_at=NOW - 1)
    run(checker(db).upgrade_due(at=NOW))

    assert card_of(db, "a_1")["since"] == NOW - 1800


def test_一直没通过检查的新号升级后进管理员待办(db):
    account = run(accounts.add(db, plan_type="plus"))
    with db.write() as conn:
        conn.execute("UPDATE state_cards SET downgrade_at=? WHERE account_id=?", (NOW - 1, account))

    assert run(checker(db).upgrade_due(at=NOW)) == [account]
    assert [q["kind"] for q in rows(db, "SELECT * FROM ops_queue")] == ["credential"]


def test_上游全局故障期间不升级(db):
    """官方宕机时把全池判故障，会把所有用户换一遍号（PRD 判定表「全局与本站」行）。"""
    make_account(db, account_id="a_busy", health="busy", since=NOW - 1800, downgrade_at=NOW - 1)
    for i in range(3):
        account = make_account(db, account_id=f"a_f{i}")
        event(db, account, kind="generate", verdict="rate_limited", at=NOW - 60)

    outage = run(health.fleet_outage(db, NOW))
    assert outage is not None and outage.verdict == "rate_limited"
    assert run(checker(db).upgrade_due(at=NOW)) == []
    assert card_of(db, "a_busy")["status"] == "busy"


def test_号太少时不判全局故障(db):
    event(db, "a_1", kind="generate", verdict="rate_limited", at=NOW - 60)
    assert run(health.fleet_outage(db, NOW)) is None

    for i in range(4):
        event(db, f"a_ok{i}", kind="generate", verdict="ok", at=NOW - 60)
    assert run(health.fleet_outage(db, NOW)) is None   # 5 个号里 1 个失败，20% < 30%


def test_窗口外的失败不算(db):
    for i in range(3):
        event(db, f"a_{i}", kind="generate", verdict="rate_limited",
              at=NOW - health.OUTAGE_WINDOW_SECONDS - 1)
    assert run(health.fleet_outage(db, NOW)) is None


# ---------------------------------------------------------------- 补探活


def test_六小时没有成功生成就补一次探活(db, seed):
    account = seed()
    checks = FakeChecks()
    hc = checker(db, checks)

    assert run(hc.due_for_probe(at=NOW)) == [account]
    assert run(hc.send_probe(account, at=NOW)) is not None

    assert checks.probes[0]["account_id"] == account
    assert checks.probes[0]["temporary_chat"] is True     # 临时对话，不进账号历史
    assert run(hc.due_for_probe(at=NOW + 5 * 3600)) == []


def test_探活成功也算成功生成_不会每轮都探(db, seed):
    """否则没人用的号会被无限探下去，而方案 4.8 要求每天最多 4 次。"""
    account = seed()
    event(db, account, kind="probe", verdict="ok", at=NOW)
    hc = checker(db)

    assert run(hc.due_for_probe(at=NOW)) == []
    assert run(hc.due_for_probe(at=NOW + config.settings.probe_idle_hours * 3600)) == [account]


def test_用户流量会顶掉探活(db, seed):
    account = seed()
    event(db, account, kind="generate", verdict="ok", at=NOW)
    assert run(checker(db).due_for_probe(at=NOW + 3600)) == []


def test_冷却中的号一律不碰(db, seed):
    """方案 4.5：旧系统最爱主动去敲正在冷却的号，这里从结构上避免。"""
    account = seed()
    with db.write() as conn:
        conn.execute("UPDATE state_cards SET cooldown_until=? WHERE account_id=?",
                     (NOW + 600, account))
    checks = FakeChecks()

    assert run(checker(db, checks).send_probe(account, at=NOW)) is None
    assert checks.probes == []


def test_故障号和已停用的号不探活(db, seed):
    account = seed(status="fault")
    checks = FakeChecks()
    assert run(checker(db, checks).send_probe(account, at=NOW)) is None
    assert checks.probes == []


def test_探活的结论按闸口的规则记账(db, seed):
    account = seed()
    checks = FakeChecks(outcome=Outcome("rate_limited", retry_after=600))
    run(checker(db, checks).send_probe(account, at=NOW))

    assert card_of(db, account)["status"] == "busy"
    # 上游给的等待时间比本站的 429 冷却短，就按本站的冷却来（闸口的规则）。
    assert card_of(db, account)["cooldown_until"] == NOW + config.settings.cooldown_429
    verdicts = [e["verdict"] for e in rows(
        db, "SELECT * FROM health_events WHERE account_id=?", (account,))]
    assert verdicts == ["rate_limited"]


# ---------------------------------------------------------------- 故障复查


def test_故障号复查节奏(db):
    normal_fault = make_account(db, account_id="a_1", health="fault")
    banned = make_account(db, account_id="a_2", health="fault",
                          reason=f"{health.BANNED_PREFIX}上游封禁")
    hc = checker(db)

    assert sorted(run(hc.due_for_recheck(at=NOW))) == [normal_fault, banned]

    event(db, normal_fault, kind="probe", verdict="upstream_error", at=NOW)
    event(db, banned, kind="probe", verdict="upstream_error", at=NOW)
    assert run(hc.due_for_recheck(at=NOW + 6 * 3600 + 1)) == [normal_fault]
    assert run(hc.due_for_recheck(at=NOW + clock.DAY - 1)) == [normal_fault]
    assert sorted(run(hc.due_for_recheck(at=NOW + clock.DAY + 1))) == [normal_fault, banned]


def test_人工下线的号不自动复查(db):
    account = make_account(db, account_id="a_1")
    run(accounts.disable(db, account, "运营下线"))
    assert run(checker(db).due_for_recheck(at=NOW + clock.DAY)) == []


def test_复查通过就恢复正常(db):
    account = make_account(db, account_id="a_1", health="fault", reason="上游限流",
                           since=NOW - 3600)
    decision = run(checker(db, FakeChecks()).recheck(account, at=NOW))

    assert decision.state == "normal"
    card = card_of(db, account)
    assert card["status"] == "normal" and card["downgrade_at"] == 0


def test_复查时仍在限流就留在繁忙(db):
    account = make_account(db, account_id="a_1", health="fault")
    checks = FakeChecks(outcome=Outcome("rate_limited", retry_after=300))

    decision = run(checker(db, checks).recheck(account, at=NOW))

    assert decision.state == "busy"
    assert card_of(db, account)["status"] == "busy"


def test_复查没通过就退回故障并且不改结论(db):
    """复查没通过不改变结论，也不该把补时的起算点往后推。"""
    account = make_account(db, account_id="a_1", health="fault", reason="上游限流",
                           since=NOW - 7200)
    checks = FakeChecks(outcome=Outcome("network_error", detail="出口连不上"))

    decision = run(checker(db, checks).recheck(account, at=NOW))

    assert decision.state == "fault"
    card = card_of(db, account)
    assert card["status"] == "fault"
    assert card["since"] == NOW - 7200 and card["reason"] == "上游限流"


# ---------------------------------------------------------------- 新号上岗


def test_新号完整检查通过才上岗(db):
    account = run(accounts.add(db, plan_type="plus"))
    hc = checker(db)

    assert run(hc.tick(at=NOW)).promoted == [account]
    assert lifecycle_of(db, account) == "normal"
    assert card_of(db, account)["status"] == "normal"


def test_完整检查不通过就不上岗(db):
    account = run(accounts.add(db, plan_type="plus"))
    checks = FakeChecks(facts=ok_facts(plan_type="free"))

    decision = run(checker(db, checks).activate(account, at=NOW))

    assert decision.state == "fault"
    assert lifecycle_of(db, account) == "probing"
    assert card_of(db, account)["status"] == "fault"


def test_读全了但生成不通也不算通过(db):
    account = run(accounts.add(db, plan_type="plus"))
    checks = FakeChecks(outcome=Outcome("rate_limited", retry_after=60))

    decision = run(checker(db, checks).activate(account, at=NOW))

    assert decision.state == "busy"
    assert lifecycle_of(db, account) == "probing"


def test_检查过的号不按轮重复查(db):
    """一次没查通就按 6 小时的节奏重试，不是每一轮都去敲门。"""
    account = run(accounts.add(db, plan_type="plus"))
    hc = checker(db)
    assert run(hc.due_for_activation(at=NOW)) == [account]

    event(db, account, kind="probe", verdict="upstream_error", at=NOW)
    assert run(hc.due_for_activation(at=NOW + config.settings.cooldown_fault - 1)) == []
    assert run(hc.due_for_activation(at=NOW + config.settings.cooldown_fault + 1)) == [account]


# ---------------------------------------------------------------- 没有证据


def test_超过十二小时没有证据就按繁忙处理(db, seed):
    account = seed()   # 一条证据都没有
    hc = checker(db)

    assert run(hc.due_for_stale_evidence(at=NOW + health.STALE_EVIDENCE_SECONDS + 1)) == [account]
    run(hc.mark_stale(account, at=NOW + health.STALE_EVIDENCE_SECONDS + 1))
    card = card_of(db, account)
    assert card["status"] == "busy" and "没有任何证据" in card["reason"]


def test_有证据就不算没证据(db, seed):
    account = seed()
    at = NOW + health.STALE_EVIDENCE_SECONDS + 1
    event(db, account, kind="history", verdict="ok", at=at - 3600)   # 一小时前还有动静
    assert run(checker(db).due_for_stale_evidence(at=at)) == []


def test_资料有问题的号不会让整轮检查停摆(db):
    """**这是在线上实测抓到的。** 那 8 个指纹残缺的号让 `client.request` 抛异常，
    而检查器没接住——于是**整轮** health 任务失败，其余二十几个号的复查
    跟着一起做不了。一个坏号毒死了整批，这和调度器那条「单项失败不拖垮其余项」
    是同一个道理。

    现在它被判成**故障**：这个号确实接不了客，而「接不了客」就是故障的定义。
    恢复条件是有人把资料补全，不是等它自己好。
    """
    account = make_account(db, account_id="a_broken", health="normal")
    checker = health.HealthChecker(db, Gate(db), BrokenChecks())

    outcome = run(checker.send_probe(account, at=NOW))

    assert outcome is None, "没发出去，不能报成成功"
    card = card_of(db, account)
    assert card["status"] == "fault"
    assert "资料有问题" in card["reason"]


def test_完整检查撞上资料问题也是判故障而不是停摆(db):
    """同一个坏号的另一条路：新号上岗走的是 `full_check`。

    第一次修只接住了探活那条，`activate` 里的异常照样逃出去——线上复验时
    整轮任务又失败了一次，报的正是这条。两条路必须收敛到同一份判定。
    """
    account = make_account(db, account_id="a_broken", lifecycle="probing")
    checker = health.HealthChecker(db, Gate(db), BrokenChecks())

    decision = run(checker.activate(account, at=NOW))

    assert decision.state == "fault"
    assert card_of(db, account)["status"] == "fault"


def test_一轮检查里坏号只拖垮它自己(db):
    """**线上那一轮的形状**：坏号和好号在同一轮里等着被处理。

    坏号抛异常，好号必须照常通过完整检查上岗——否则池子会随着坏号变多
    一点一点停止自愈。
    """
    broken = run(accounts.add(db, plan_type="plus"))
    good = run(accounts.add(db, plan_type="plus"))
    checker = health.HealthChecker(db, Gate(db), BrokenChecks(broken))

    report = run(checker.tick(at=NOW))

    assert card_of(db, broken)["status"] == "fault"
    assert report.promoted == [good]


def test_同一种待办没办结之前只记一条(db):
    """一个资料有问题的号每 6 小时复查一次，一天会在人的清单上刷 4 条同样的行。

    清单是给人看的，重复项会把它淹掉；人办结之后同类问题重新记一条。
    """
    account = make_account(db, account_id="a_broken", health="normal")
    checker = health.HealthChecker(db, Gate(db), BrokenChecks())

    run(checker.send_probe(account, at=NOW, recheck=True))
    run(checker.send_probe(account, at=NOW + 1, recheck=True))
    assert len(ops_queue(db, "credential")) == 1

    with db.write() as conn:
        conn.execute("UPDATE ops_queue SET state='done'")
    run(checker.send_probe(account, at=NOW + 2, recheck=True))

    assert len(ops_queue(db, "credential")) == 2


class BrokenChecks:
    """探活与完整检查都抛「资料有问题」；给一个号编号就只对它抛。"""

    def __init__(self, only: str | None = None) -> None:
        self.only = only

    def _maybe_raise(self, account_id: str) -> None:
        if self.only is None or account_id == self.only:
            raise AccountMisconfigured("画像缺 impersonate")

    async def probe(self, lease, *, temporary_chat, message):
        self._maybe_raise(lease.account_id)
        return Outcome("ok")

    async def full_check(self, lease):
        self._maybe_raise(lease.account_id)
        return ok_facts()
