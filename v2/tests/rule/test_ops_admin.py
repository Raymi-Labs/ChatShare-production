"""管理后台的规则层测试（方案 8、PRD 09）。

只测业务逻辑，不测页面。重点三块：登录与限流、留痕与待办队列、首页与报障查询，
以及三个「会动用户权益」的操作（补时、换号、退款）都不许跳过预览与留痕。
"""
import asyncio
from dataclasses import replace

import pytest

from chatshare import clock, config, ids
from chatshare.errors import Conflict, Denied, NotFound
from chatshare.ops import admin, tasks
from chatshare.ops.admin import RequestRow
from chatshare.pool.egress_health import EgressHealth
from chatshare.pool.health import TickReport
from chatshare.upstream.gate import Gate


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- 造数据


def _user(db, user_id="u_1", email=None, *, created_at=None):
    with db.write() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users(user_id, email, password_hash, created_at)"
            " VALUES (?,?,?,?)",
            (user_id, email or f"{user_id}@x.c", "x", clock.now() if created_at is None else created_at))


def _offer(db, offer_id="plus-1-30d", *, price_minor=15400):
    with db.write() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO offers(offer_id, tier, vehicle, days, price_minor)"
            " VALUES (?, 'plus', 1, 30, ?)", (offer_id, price_minor))


_NOW = object()   # 哨兵：区分「没给」和「明确给 None」（待付款订单没有 paid_at）


def _order(db, order_id="o_1", *, user_id="u_1", status="paid", amount_minor=15400,
           paid_at=_NOW, created_at=_NOW):
    _offer(db, price_minor=amount_minor)
    with db.write() as conn:
        conn.execute(
            "INSERT INTO orders(order_id, user_id, offer_id, tier, vehicle, days, amount_minor,"
            " status, created_at, paid_at) VALUES (?,?,'plus-1-30d','plus',1,30,?,?,?,?)",
            (order_id, user_id, amount_minor, status,
             clock.now() if created_at is _NOW else created_at,
             clock.now() if paid_at is _NOW else paid_at))


def _entitlement(db, entitlement_id="e_1", *, user_id="u_1", tier="plus", vehicle=1,
                 ends_at=None, home_account_id=None):
    with db.write() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO entitlements(entitlement_id, user_id, tier, vehicle,"
            " starts_at, ends_at, retained_until, home_account_id, state, created_at)"
            " VALUES (?,?,?,?,?,?,0,?,'active',?)",
            (entitlement_id, user_id, tier, vehicle, clock.now(),
             clock.now() + 86400 if ends_at is None else ends_at, home_account_id, clock.now()))


def _seat(db, account_id, entitlement_id="e_1", *, state="active", user_id="u_1"):
    _user(db, user_id)
    with db.write() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO entitlements(entitlement_id, user_id, tier, vehicle, starts_at,"
            " ends_at, retained_until, state, created_at) VALUES (?,?,'plus',1,?,?,0,'active',?)",
            (entitlement_id, user_id, clock.now(), clock.now() + 86400, clock.now()))
        conn.execute(
            "INSERT INTO seats(entitlement_id, account_id, state, reason, assigned_at)"
            " VALUES (?,?,?,'assign',?)", (entitlement_id, account_id, state, clock.now()))


def _credit_use(db, turn_id="t_1", *, user_id="u_1", at=None):
    with db.write() as conn:
        conn.execute(
            "INSERT INTO credit_uses(turn_id, user_id, kind, at) VALUES (?,?,'chat',?)",
            (turn_id, user_id, clock.now() if at is None else at))


def _evidence(db, account_id, verdict, *, at=None):
    with db.write() as conn:
        conn.execute(
            "INSERT INTO health_events(account_id, kind, verdict, detail, at)"
            " VALUES (?, 'generate', ?, '', ?)",
            (account_id, verdict, clock.now() if at is None else at))


def _login_as(monkeypatch, *, user="root", password="s3cret"):
    """把凭据放进 config（唯一配置来源），返回账号名与口令。"""
    monkeypatch.setattr(config, "settings", replace(
        config.settings, admin_user=user,
        admin_password_hash=ids.digest(password, salt=f"admin-password:{user}")))
    return user, password


@pytest.fixture
def admin_env(monkeypatch):
    """配好一份凭据，并把进程内的失败计数清掉（它是模块级的，会跨测试累积）。"""
    admin.reset_login_limits()
    yield _login_as(monkeypatch)
    admin.reset_login_limits()


# ---------------------------------------------------------------- 登录


def test_凭据没配置就不给登录(monkeypatch):
    """没有默认口令：配置缺失就是拒绝，不是放行一个 admin/admin。"""
    monkeypatch.setattr(config, "settings", replace(
        config.settings, admin_user="", admin_password_hash=""))
    assert not admin.configured()
    with pytest.raises(Denied, match="未配置"):
        admin.login("root", "whatever")


def test_账号密码对了才给进(admin_env):
    user, password = admin_env
    session = admin.login(user, password, source="1.2.3.4")
    assert session.actor == admin.ACTOR
    assert session.at == clock.now()


def test_密码不对会被拒(admin_env):
    user, _ = admin_env
    with pytest.raises(Denied, match="不正确"):
        admin.login(user, "wrong", source="1.2.3.4")


def test_短时间失败太多就锁住(admin_env):
    """登录页要能挡暴力尝试；只有一份凭据，猜中就是全盘。"""
    user, password = admin_env
    for _ in range(admin.LOGIN_MAX_FAILURES):
        with pytest.raises(Denied):
            admin.login(user, "wrong", source="1.2.3.4")

    with pytest.raises(Denied, match="次数过多"):
        admin.login(user, password, source="1.2.3.4")
    # 换个来源不受影响：锁的是来源，不是整个后台
    assert admin.login(user, password, source="5.6.7.8").actor == admin.ACTOR


def test_成功一次就把失败计数清掉(admin_env):
    user, password = admin_env
    for _ in range(admin.LOGIN_MAX_FAILURES - 1):
        with pytest.raises(Denied):
            admin.login(user, "wrong", source="1.2.3.4")
    admin.login(user, password, source="1.2.3.4")
    for _ in range(admin.LOGIN_MAX_FAILURES - 1):
        with pytest.raises(Denied):
            admin.login(user, "wrong", source="1.2.3.4")
    assert admin.login(user, password, source="1.2.3.4").actor == admin.ACTOR


# ---------------------------------------------------------------- 留痕


def test_改数据要留下改前改后(db):
    run(admin.record(db, "compensate", subject="e_1", before={"ends_at": 100},
                     after={"ends_at": 200}))

    row = run(admin.trail(db))[0]
    assert row.actor == admin.ACTOR
    assert row.action == "compensate"
    assert '"ends_at": 100' in row.before
    assert '"ends_at": 200' in row.after
    assert row.ok


def test_留痕只留三十天(db):
    run(admin.record(db, "old", at=clock.now() - 31 * clock.DAY))
    run(admin.record(db, "fresh"))

    removed = run(admin.prune_audit(db))

    assert removed == 1
    assert [row.action for row in run(admin.trail(db))] == ["fresh"]


def test_留痕不影响业务账本(db):
    """留痕 30 天，账本永久——两件事分得很清楚（方案 8.2）。"""
    _user(db)
    _entitlement(db)
    run(admin.record(db, "compensate", at=clock.now() - 31 * clock.DAY))

    run(admin.prune_audit(db))

    assert run(admin.preview_compensation(db, "e_1", 3600)).ends_at_before > 0


# ---------------------------------------------------------------- 待办与推送


def test_待办类型必须在名单里(db):
    with pytest.raises(ValueError):
        run(admin.enqueue(db, "随便写的类型"))


def test_关掉待办要留谁关的(db):
    item_id = run(admin.enqueue(db, "no_capacity", subject="u_1", detail="没有空车"))
    run(admin.resolve(db, item_id))

    assert run(admin.open_items(db)) == []
    assert [row.action for row in run(admin.trail(db))] == ["queue_done"]


def test_已经关掉的待办不能再关一次(db):
    item_id = run(admin.enqueue(db, "credential", subject="a_1"))
    run(admin.resolve(db, item_id, state=admin.DISMISSED))
    with pytest.raises(NotFound):
        run(admin.resolve(db, item_id))


def test_待推送的记录单独排队(db):
    """告警推送本期不做，但记录先写（方案 8.6）：将来接上邮件/机器人即可。"""
    run(admin.enqueue(db, "identity", subject="a_1", detail="身份对不上", push=True))

    assert [item.subject for item in run(admin.pending_push(db))] == ["a_1"]
    assert run(admin.open_items(db)) == []


# ---------------------------------------------------------------- 首页


def test_首页四块(db, seed):
    account = seed("a_1")
    _user(db, "u_1")
    _user(db, "u_2", created_at=clock.now() - 2 * clock.DAY)
    _credit_use(db, "t_1", user_id="u_1")
    _credit_use(db, "t_2", user_id="u_2", at=clock.now() - 2 * clock.DAY)
    _order(db, "o_1", user_id="u_1", amount_minor=15400)
    _order(db, "o_2", user_id="u_2", amount_minor=5100, paid_at=clock.now() - 2 * clock.DAY)
    _seat(db, account, "e_1")
    run(admin.enqueue(db, "release_cleanup", subject=account, detail="席位释放后未清理"))

    page = run(admin.home(db))

    assert [item.kind for item in page.todo] == ["release_cleanup"]
    assert {row.status: row.passengers for row in page.fleet}["normal"] == 1
    assert page.business.signups == 1                 # 两天前注册的不算
    assert page.business.first_chats == 1             # 两天前就已经用过的也不算
    assert page.business.payments == 1
    assert page.business.revenue_minor == 15400


def test_首页事故提示写清官方异常(db, seed):
    for index in range(3):
        account = seed(f"a_{index}")
        _evidence(db, account, "upstream_error")

    page = run(admin.home(db))

    assert len(page.incidents) == 1
    assert "3/3" in page.incidents[0]


def test_一切正常时首页没有事故提示(db, seed):
    seed("a_1")
    assert run(admin.home(db)).incidents == ()


# ---------------------------------------------------------------- 报障查询


class FakeLog:
    """假的诊断日志（第 7 章那套还没落地）。"""

    def __init__(self, *, owner="u_1"):
        self.owner = owner

    async def recent(self, user_id, *, limit):
        return [RequestRow(clock.now() - 60, "chat", "failed", "上游 429", "r_abc")][:limit]

    async def owner_of(self, request_id):
        return self.owner if request_id == "r_abc" else None


def test_报障查询一屏看到权益座位换号和补时(db, seed):
    account = seed("a_1")
    _user(db, "u_1", "who@x.c")
    _entitlement(db, "e_1", ends_at=clock.now() + 7 * clock.DAY, home_account_id=account)
    _seat(db, account, "e_1")
    run(admin.record(db, "compensate", subject="e_1"))
    with db.write() as conn:
        conn.execute(
            "INSERT INTO compensations(entitlement_id, seconds, reason, detail, at)"
            " VALUES ('e_1', 7200, 'fault', '账号故障', ?)", (clock.now(),))
        conn.execute(
            "INSERT INTO swap_records(entitlement_id, user_id, from_account_id, to_account_id,"
            " reason, swapped_at) VALUES ('e_1','u_1','a_old','a_1','账号故障',?)", (clock.now(),))

    found = run(admin.support(db, email="WHO@x.c", log=FakeLog()))

    assert found.user_id == "u_1"
    assert found.email == "who@x.c"
    assert len(found.entitlements) == 1
    assert found.seats[0].account_id == account
    assert found.seats[0].health == "normal"
    assert found.compensations[0]["seconds"] == 7200
    assert found.swaps[0].from_account_id == "a_old"
    assert found.requests[0].request_id == "r_abc"
    assert "7 天" in found.coverage


def test_按请求号查得到人(db, seed):
    seed("a_1")
    _user(db, "u_1", "who@x.c")

    found = run(admin.support(db, request_id="r_abc", log=FakeLog()))

    assert found.user_id == "u_1"


def test_日志没接入时请求号查不了但邮箱能查(db, seed):
    """日志体系未落地：查不到就说查不到，不能装作「没有这条记录」。"""
    seed("a_1")
    _user(db, "u_1", "who@x.c")

    with pytest.raises(NotFound, match="日志"):
        run(admin.support(db, request_id="r_abc"))

    found = run(admin.support(db, email="who@x.c"))
    assert found.requests is None
    assert "未接入" in found.coverage


def test_查不到的用户如实说查不到(db):
    with pytest.raises(NotFound):
        run(admin.support(db, email="nobody@x.c"))


# ---------------------------------------------------------------- 补时


def test_补时先预览后确认(db):
    _user(db)
    _entitlement(db, "e_1", ends_at=clock.now() + 3600)

    preview = run(admin.preview_compensation(db, "e_1", 2 * 3600, detail="号故障 2 小时"))
    assert preview.ends_at_after == preview.ends_at_before + 2 * 3600

    applied = run(admin.apply_compensation(db, "e_1", 2 * 3600, detail="号故障 2 小时"))

    assert applied.ends_at_after == preview.ends_at_after
    assert run(admin.preview_compensation(db, "e_1", 0)).ends_at_before == applied.ends_at_after
    with db.read() as conn:
        rows = conn.execute("SELECT seconds, reason, detail FROM compensations").fetchall()
    assert [(row["seconds"], row["reason"]) for row in rows] == [(7200, "manual")]
    assert [row.action for row in run(admin.trail(db))] == ["compensate"]


# ---------------------------------------------------------------- 退款


def test_退款走完到已退款并留痕(db):
    _user(db)
    _order(db, "o_1", amount_minor=15400)

    async def accepted(order_id, amount_minor):
        return True

    result = run(admin.refund(db, "o_1", reason="duplicate", channel=accepted))

    assert result.state == "refunded"
    assert result.amount_minor == 15400
    row = run(admin.trail(db))[0]
    assert row.action == "refund" and row.ok
    assert "重复扣款" in row.after
    with db.read() as conn:
        assert conn.execute("SELECT status FROM orders WHERE order_id='o_1'").fetchone()[0] == "refunded"


def test_渠道拒绝就回到已付款(db):
    """钱没退回去，订单不能停在「正在退款」那种假状态上。"""
    _user(db)
    _order(db, "o_1")

    async def refused(order_id, amount_minor):
        return False

    result = run(admin.refund(db, "o_1", reason="mistake", channel=refused))

    assert result.state == "paid"
    assert run(admin.trail(db))[0].ok is False
    with db.read() as conn:
        assert conn.execute("SELECT status FROM orders WHERE order_id='o_1'").fetchone()[0] == "paid"


def test_退款只处理三种情况(db):
    _user(db)
    _order(db, "o_1")

    async def accepted(order_id, amount_minor):
        return True

    with pytest.raises(ValueError, match="不在名单"):
        run(admin.refund(db, "o_1", reason="反悔了", channel=accepted))


def test_没付款的订单不能退款(db):
    _user(db)
    _order(db, "o_1", status="pending", paid_at=None)

    async def accepted(order_id, amount_minor):
        return True

    with pytest.raises(Conflict):
        run(admin.refund(db, "o_1", reason="mistake", channel=accepted))


# ---------------------------------------------------------------- 换号与下线


def test_手动换号走池子那条路(db, seed):
    """补时按小时向上取整，原因记人工——本站的问题不能写成号的问题。"""
    broken = seed("a_broken", status="fault")
    seed("a_spare")
    _user(db)
    _entitlement(db, "e_1")
    _seat(db, broken, "e_1")
    with db.write() as conn:
        conn.execute("UPDATE state_cards SET since=? WHERE account_id=?",
                     (clock.now() - 5400, broken))   # 用户已经 1.5 小时用不了

    swapped = run(admin.swap_seat(db, broken, reason="客服手工换号"))

    assert [item.to_account_id for item in swapped] == ["a_spare"]
    assert swapped[0].compensated_seconds == 2 * 3600     # 1.5 小时按小时向上取整
    with db.read() as conn:
        record = conn.execute("SELECT * FROM swap_records WHERE user_id='u_1'").fetchone()
        assert (record["from_account_id"], record["to_account_id"]) == (broken, "a_spare")
        assert conn.execute("SELECT reason FROM compensations WHERE entitlement_id='e_1'"
                            ).fetchone()[0] == "manual"
        assert conn.execute("SELECT account_id FROM seats"
                            " WHERE entitlement_id='e_1' AND state='active'").fetchone()[0] == "a_spare"
    assert [row.action for row in run(admin.trail(db))] == ["swap"]


def test_手动下线按故障流程处理(db, seed):
    account = seed("a_1")

    run(admin.disable_account(db, account, reason="凭据泄露"))

    with db.read() as conn:
        lifecycle = conn.execute("SELECT status, disabled_at FROM accounts WHERE account_id=?",
                                 (account,)).fetchone()
        card = conn.execute("SELECT status, reason FROM state_cards WHERE account_id=?",
                            (account,)).fetchone()
    assert lifecycle["status"] == "disabled"
    assert lifecycle["disabled_at"] == clock.now()
    assert card["status"] == "fault"
    assert card["reason"].startswith("人工下线：")
    assert [row.action for row in run(admin.trail(db))] == ["disable_account"]


# ---------------------------------------------------------------- 后台一轮


class _NoopData:
    """空的账号数据口：这一轮里没有需要清理的号，它不会被用到。"""

    async def clear(self, lease, target):
        return None

    async def read(self, lease, target):
        return ""


class _FakeChecker:
    async def tick(self, at):
        return TickReport()


def test_一轮后台任务顺手关掉超时订单和过期留痕(db):
    """关单和留痕清理都是「该跑的活」，不能靠人记得去点（PRD Q46、方案 8.2）。"""
    _user(db)
    _order(db, "o_old", status="pending", paid_at=None, created_at=clock.now() - 16 * 60)
    _order(db, "o_fresh", status="pending", paid_at=None)
    run(admin.record(db, "old", at=clock.now() - 31 * clock.DAY))
    deps = tasks.Deps(gate=Gate(db), checker=_FakeChecker(), account_cleaner=_NoopData(),
                      egress_health=EgressHealth())

    result = run(tasks.run_all(db, deps=deps))

    assert result["close_orders"] == ["o_old"]
    assert result["prune_audit"] == 1
    assert run(admin.trail(db)) == []
    with db.read() as conn:
        statuses = dict(conn.execute("SELECT order_id, status FROM orders").fetchall())
    assert statuses == {"o_old": "closed", "o_fresh": "pending"}
