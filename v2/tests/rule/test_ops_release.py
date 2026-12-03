"""释放清理的规则层测试（方案 3.3 的硬要求）。

这一组测试是按「泄漏会怎么复发」写的：不是「函数返回了 True」，而是
**上一个用户的信息有没有可能进到下一个用户的对话里**。

三件事必须成立：
  1. 清完要读回验证，读得回来就不算清干净；
  2. 没清干净的号不许重新分配（队列项留着，blocking 里有它）；
  3. 读回来的内容不许被抄到别的地方——那是把泄漏换个地方再存一份。
"""
import asyncio

import pytest

from chatshare import clock
from chatshare.errors import ChatShareError, Conflict
from chatshare.ops import release, tasks
from chatshare.pool.egress_health import EgressHealth
from chatshare.pool.health import TickReport
from chatshare.upstream.gate import Gate, Outcome


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- 假替身


class FakeData:
    """假的账号数据口：记下每次调用，按配置决定「读回」什么。"""

    def __init__(self, *, leftover=None, fail=None):
        self.leftover = dict(leftover or {})   # 目标 → 读回的内容
        self.fail = dict(fail or {})           # 目标 → 抛的异常
        self.calls: list[tuple[str, str]] = []
        self.leases: list[int] = []

    async def clear(self, lease, target):
        self.calls.append(("clear", target))
        self.leases.append(id(lease))
        if target in self.fail:
            raise self.fail[target]

    async def read_back(self, lease, target):
        """读回这一项还剩什么。**返回空序列才算干净**——
        读得回来就是没清掉（可能上游拒了、可能只清了一半）。"""
        self.calls.append(("read_back", target))
        self.leases.append(id(lease))
        left = self.leftover.get(target, "")
        return [left] if left else []


def _solo_seat(db, account_id, *, user_id="u_1", seat_state="released", vehicle=1,
               entitlement_id="e_1", reason="assign"):
    """造一份权益和它的席位。默认状态是「独享席位已经释放」。"""
    with db.write() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users(user_id, email, password_hash, created_at)"
            " VALUES (?,?,?,?)", (user_id, f"{user_id}@x.c", "x", clock.now()))
        conn.execute(
            "INSERT OR REPLACE INTO entitlements(entitlement_id, user_id, tier, vehicle, starts_at,"
            " ends_at, retained_until, state, created_at) VALUES (?,?,'plus',?,?,?,0,'active',?)",
            (entitlement_id, user_id, vehicle, clock.now(), clock.now(), clock.now()))
        cursor = conn.execute(
            "INSERT INTO seats(entitlement_id, account_id, state, reason, assigned_at, released_at)"
            " VALUES (?,?,?,?,?,?)",
            (entitlement_id, account_id, seat_state, reason, clock.now(),
             clock.now() if seat_state == "released" else None))
        return int(cursor.lastrowid)


def _queue_rows(db):
    with db.read() as conn:
        return conn.execute("SELECT * FROM ops_queue ORDER BY id").fetchall()


# ---------------------------------------------------------------- 清干净


def test_四项都清掉并且读回验证通过才算干净(db, seed):
    account = seed("a_1")
    seat_id = _solo_seat(db, account)
    data = FakeData()

    report = run(release.cleanup(db, account, gate=Gate(db), cleaner=data))

    assert report.clean
    assert report.cleared == release.CLEANUP_TARGETS
    # 四项都清了、也都读回了，一次不多一次不少
    assert data.calls == [item for target in release.CLEANUP_TARGETS
                          for item in (("clear", target), ("read_back", target))]
    assert seat_id > 0


def test_四项在同一个租约里做完(db, seed):
    """清一半换出口，上游会看到两个 IP 在改同一个账号的设置。"""
    account = seed("a_1")
    gate = Gate(db)
    data = FakeData()

    run(release.cleanup(db, account, gate=gate, cleaner=data))

    assert len(set(data.leases)) == 1
    assert gate.counters.account_inflight(account) == 0   # 租约已经还回去了


def test_读回还有内容就不算清干净(db, seed):
    """「发一条清除指令就算清干净了」不算——这是这条测试存在的理由。"""
    account = seed("a_1")
    data = FakeData(leftover={"memories": "我是北京的一名医生，习惯用中文回答"})

    report = run(release.cleanup(db, account, gate=Gate(db), cleaner=data))

    assert report.state == release.DIRTY
    assert "memories" not in report.cleared
    assert "instructions" in report.cleared
    assert report.failed and report.failed[0][0] == "memories"
    assert "读回仍有内容" in report.failed[0][1]


def test_上游报错也只算没清掉(db, seed):
    account = seed("a_1")
    data = FakeData(fail={"workspace": ChatShareError("上游 500")})

    report = run(release.cleanup(db, account, gate=Gate(db), cleaner=data))

    assert report.state == release.DIRTY
    assert dict(report.failed)["workspace"] == "上游 500"
    # 一项失败不影响其他三项
    assert set(report.cleared) == {"memories", "instructions", "personalization"}


def test_读回来的内容不许抄进库里(db, seed):
    """读回来的正是上一个用户的隐私。把它写进队列或留痕，等于换个地方再存一份。"""
    secret = "我是北京的一名医生，家住朝阳区"
    account = seed("a_1")
    data = FakeData(leftover={"memories": secret})

    run(release.cleanup(db, account, gate=Gate(db), cleaner=data))

    with db.read() as conn:
        dumped = " ".join(
            str(value)
            for table in ("ops_queue", "audit_events", "health_events")
            for row in conn.execute(f"SELECT * FROM {table}")
            for value in tuple(row))
    assert secret not in dumped
    assert "读回仍有内容" in dumped


def test_冷却中的号一个字节都不发(db, seed):
    """旧系统最大的错误来源：检查任务优先去敲正在冷却的号。这里必须不敲。"""
    account = seed("a_1")
    gate = Gate(db)
    lease = run(gate.acquire(account, "generate"))
    run(lease.release(Outcome("rate_limited", retry_after=600)))

    data = FakeData()
    report = run(release.cleanup(db, account, gate=gate, cleaner=data))

    assert report.state == release.WAITING
    assert data.calls == []
    assert "冷却" in report.detail


def test_故障态的号也清不了(db, seed):
    """闸口对故障号一律拒绝放行，这里如实记成「等待」，不绕过去。"""
    account = seed("a_1", status="fault")
    report = run(release.cleanup(db, account, gate=Gate(db), cleaner=FakeData()))
    assert report.state == release.WAITING


# ---------------------------------------------------------------- 队列与放行


def test_释放出来的独享号会被记成待办(db, seed):
    account = seed("a_1")
    seat_id = _solo_seat(db, account)

    added = run(release.note(db))

    assert added == [account]
    item = _queue_rows(db)[0]
    assert item["kind"] == "release_cleanup"
    assert item["subject"] == account
    assert item["detail"].startswith(f"seat:{seat_id} ")


def test_一个席位只记一次(db, seed):
    account = seed("a_1")
    _solo_seat(db, account)

    assert run(release.note(db)) == [account]
    assert run(release.note(db)) == []
    assert len(_queue_rows(db)) == 1


def test_拼车号不清理(db, seed):
    """拼车档记忆是关的，而且没有「一个人独占一个号」的阶段（方案 3.3）。"""
    account = seed("a_1")
    _solo_seat(db, account, vehicle=3)

    assert run(release.note(db)) == []
    assert _queue_rows(db) == []


def test_号上还有人在坐就不清理(db, seed):
    """先释放席位再清号。顺序反了，清理期间用户还在用这个号。"""
    account = seed("a_1")
    seat_id = _solo_seat(db, account, seat_state="active")

    with pytest.raises(Conflict):
        run(release.release(db, account, seat_id=seat_id, reason="手工释放",
                            gate=Gate(db), cleaner=FakeData()))


def test_清干净的号才允许再分配(db, seed):
    account = seed("a_1")
    _solo_seat(db, account)
    gate = Gate(db)

    assert run(release.run(db, gate=gate, cleaner=FakeData()))[0].clean
    assert run(release.blocking(db)) == []
    assert _queue_rows(db)[0]["state"] == "done"


def test_没清干净的号一直挡着不给分配(db, seed):
    account = seed("a_1")
    _solo_seat(db, account)
    gate = Gate(db)

    report = run(release.run(db, gate=gate, cleaner=FakeData(leftover={"memories": "上一个人的记忆"})))

    assert report[0].state == release.DIRTY
    assert run(release.blocking(db)) == [account]
    item = _queue_rows(db)[0]
    assert item["state"] == "open"
    assert item["detail"].startswith("seat:")          # 席位引用还在：幂等靠它
    assert "记忆" in item["detail"]                     # 哪一项没清掉，管理员要看得见


def test_补上一轮没清干净的还能接着清(db, seed):
    account = seed("a_1")
    _solo_seat(db, account)
    gate = Gate(db)

    run(release.run(db, gate=gate, cleaner=FakeData(leftover={"memories": "记忆没清掉"})))
    reports = run(release.run(db, gate=gate, cleaner=FakeData()))

    assert reports[0].clean
    assert run(release.blocking(db)) == []
    assert len(_queue_rows(db)) == 1                    # 还是那一行，没有多出来
    assert _queue_rows(db)[0]["state"] == "done"


def test_清完一轮之后新释放的号还能被记上(db, seed):
    account = seed("a_1")
    _solo_seat(db, account)
    gate = Gate(db)
    run(release.run(db, gate=gate, cleaner=FakeData()))

    _solo_seat(db, account, user_id="u_2", entitlement_id="e_2")
    assert run(release.note(db)) == [account]
    assert len(_queue_rows(db)) == 2


def test_等待中的号不会被误关掉(db, seed):
    """闸口不放行时清不掉，但也没清——队列项必须留着。"""
    account = seed("a_1")
    _solo_seat(db, account)
    gate = Gate(db)
    lease = run(gate.acquire(account, "generate"))
    run(lease.release(Outcome("rate_limited", retry_after=600)))

    reports = run(release.run(db, gate=gate, cleaner=FakeData()))

    assert reports[0].state == release.WAITING
    assert _queue_rows(db)[0]["state"] == "open"
    assert release._SEAT_REF.match(_queue_rows(db)[0]["detail"]) is not None


def test_别人的待办不动(db, seed):
    """队列是共用的。不是本模块写的行，清理流程不许碰。"""
    account = seed("a_1")
    with db.write() as conn:
        conn.execute("INSERT INTO ops_queue(kind, subject, detail, state, created_at)"
                     " VALUES ('identity', ?, '身份不一致', 'open', ?)", (account, clock.now()))

    assert run(release.pending(db)) == []
    assert run(release.blocking(db)) == []
    assert len(_queue_rows(db)) == 1


def test_已释放但换回来的人还在号上就不清理(db, seed):
    """换回之后号上又有活跃席位，这时候它不是「释放出来的号」。"""
    account = seed("a_1")
    _solo_seat(db, account)
    _solo_seat(db, account, user_id="u_2", entitlement_id="e_2", seat_state="active")

    assert run(release.note(db)) == []
    # 直接调清理是管理员动作，号上有人就如实报错——**不能悄悄放过去**。
    # 后台那一轮（`run`）则跳过它，那种场景下不该让一个号把整轮带崩。
    with pytest.raises(Conflict, match="还有活跃"):
        run(release.cleanup(db, account, gate=Gate(db), cleaner=FakeData()))


# ---------------------------------------------------------------- 后台一轮


class FakeChecker:
    """假的健康检查器：这一组测的是任务的编排，池子那套判定有自己的测试。"""

    def __init__(self):
        self.calls: list[int] = []

    async def tick(self, at):
        self.calls.append(at)
        return TickReport()


def _expired_solo(db, account_id, *, user_id="u_1", entitlement_id="e_1"):
    """一个已经到期、保留期也过了的独享号。席位还挂在号上，等结算去释放。"""
    with db.write() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users(user_id, email, password_hash, created_at)"
            " VALUES (?,?,?,?)", (user_id, f"{user_id}@x.c", "x", clock.now()))
        conn.execute(
            "INSERT INTO entitlements(entitlement_id, user_id, tier, vehicle, starts_at, ends_at,"
            " retained_until, state, created_at) VALUES (?,?,'plus',1,?,?,?, 'active', ?)",
            (entitlement_id, user_id, clock.now() - 86400, clock.now() - 100,
             clock.now() - 10, clock.now() - 86400))
        conn.execute(
            "INSERT INTO seats(entitlement_id, account_id, state, reason, assigned_at)"
            " VALUES (?,?,'active','assign',?)", (entitlement_id, account_id, clock.now() - 86400))


def test_一轮后台任务把释放出来的号清干净(db, seed):
    """全线贯通：到期结算 → 席位释放 → 记待办 → 清理 → 读回验证 → 关掉待办。

    顺序不能反：先释放席位才有号需要清理；先清理的话，用户还在号上就清了。
    """
    account = seed("a_1")
    _expired_solo(db, account)
    checker = FakeChecker()
    deps = tasks.Deps(gate=Gate(db), checker=checker, account_cleaner=FakeData(),
                      egress_health=EgressHealth())

    result = run(tasks.run_all(db, deps=deps))

    assert checker.calls == [clock.now()]                 # 健康检查这一轮跑过了
    assert result["expiries"].released == ("e_1",)        # 席位在这一轮释放
    assert result["release_cleanup"][0].clean             # 紧接着清理，并且读回验证通过
    assert run(release.blocking(db)) == []
    assert _queue_rows(db)[0]["state"] == "done"
    with db.read() as conn:
        assert conn.execute("SELECT state FROM seats WHERE entitlement_id='e_1'"
                            ).fetchone()["state"] == "released"

