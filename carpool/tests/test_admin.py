"""管理动作：补时、换号、退款、封号、改价、审计。

这一份测的是**库里的状态变化**，不是页面（页面在 `test_web`）。

最要紧的一条在最上面：**补时要能在重算里活下来**。到期时间永远从流水重算，
所以「补时」如果不是一条流水，它就会在下一次重算时消失——而用户已经在客服
那里得到过承诺。这一类错很难发现：补完当天看起来是对的，等他续费一次就没了。
"""
from __future__ import annotations

import pytest
from carpool.errors import SoldOut

from carpool import (
    accounts,
    admin,
    allocate,
    audit,
    clock,
    entitlements,
    offers,
    ops,
    orders,
    seats,
    users,
)
from carpool import seats as seatmod
from tests.conftest import add_account, make_user

MONTH = offers.offer_id_of("plus", 3, 30)
ACCOUNT = "acc-1"
OTHER = "acc-2"


@pytest.fixture(autouse=True)
def _pool(db):
    add_account(db, ACCOUNT)
    add_account(db, OTHER)


def _buy(db, user_id, offer_id=MONTH, at=None, txn="t1"):
    def job(conn):
        order = orders.create_on(conn, user_id, offer_id, at)
        orders.pay_on(conn, order.order_id, txn, order.amount_minor, at)
        return entitlements.find_on(conn, user_id, order.tier, order.seats)
    return db.write_now(job)


def _admin(db, username="boss") -> str:
    """造一个管理员账号，返回 admin_id。"""
    from carpool import admins
    return db.write_now(lambda c: admins.create_on(c, username, "pw123456"))


# ---------------------------------------------------------------- 补时


def test_补时把到期时间往后推(db, at):
    user = make_user(db)
    ent = _buy(db, user, at=at)

    db.write_now(lambda c: admin.compensate_on(
        c, ent.entitlement_id, 3 * clock.DAY, "上游故障补时", "boss@example.com", at))

    after = db.read_now(lambda c: entitlements.get_on(c, ent.entitlement_id))
    assert after.ends_at == at + 33 * clock.DAY
    assert after.retained_until == after.ends_at + 3 * clock.DAY, "保留期要跟着走"
    assert after.usable(at + 31 * clock.DAY), "补完之后应该还能用"


def test_补时能在重算里活下来(db, at):
    """**这一条是这个功能能不能成立的分水岭。**

    重算会把 `ends_at` 从订单流水重新算一遍。补时如果不在流水里，
    用户下一次续费（或者我们退一笔款）就会把它抹掉——而账面上看起来
    什么都没发生。
    """
    user = make_user(db)
    ent = _buy(db, user, at=at)
    db.write_now(lambda c: admin.compensate_on(
        c, ent.entitlement_id, 3 * clock.DAY, "上游故障补时", "boss", at))

    # 续一次费：这会触发一次完整重算。
    # 第 10 天续 30 天 → 从**原到期日**（第 30 天）往后加，再叠加 3 天补时。
    # 早续不吃天数，所以是 30 + 30 + 3，不是 10 + 30 + 3。
    renewed = _buy(db, user, at=at + 10 * clock.DAY, txn="t2")
    assert renewed.ends_at == at + 60 * clock.DAY + 3 * clock.DAY


def test_退款重算不会抹掉补时(db, at):
    """退掉一笔之后重算，补时还在。

    第 10 天续的 30 天：两笔都在的时候到期日是第 60 天，补 2 天 → 第 62 天。
    然后退掉**第一笔**：只剩续费那一笔，从它的付款时间（第 10 天）起算 30 天
    → 第 40 天，再加补的 2 天 → 第 42 天。补的那两天一直在。
    """
    user = make_user(db)
    first_order_ent = _buy(db, user, at=at)
    ent = _buy(db, user, at=at + 10 * clock.DAY, txn="t2")
    assert ent.entitlement_id == first_order_ent.entitlement_id, "续费动的是同一张权益"
    db.write_now(lambda c: admin.compensate_on(
        c, ent.entitlement_id, 2 * clock.DAY, "补偿", "boss", at))
    assert db.read_now(lambda c: entitlements.get_on(
        c, ent.entitlement_id)).ends_at == at + 60 * clock.DAY + 2 * clock.DAY

    first = db.read_now(lambda c: orders.of_user_on(c, user))[-1]
    db.write_now(lambda c: orders.refund_on(c, first.order_id, at))

    after = db.read_now(lambda c: entitlements.get_on(c, ent.entitlement_id))
    assert after.ends_at == at + 10 * clock.DAY + 30 * clock.DAY + 2 * clock.DAY


def test_全退之后补时不复活那张权益(db, at):
    """钱退干净了，那张票就结束了——补时是给「还在用的票」的。"""
    user = make_user(db)
    ent = _buy(db, user, at=at)
    db.write_now(lambda c: admin.compensate_on(
        c, ent.entitlement_id, 5 * clock.DAY, "补偿", "boss", at))
    order = db.read_now(lambda c: orders.of_user_on(c, user))[0]
    db.write_now(lambda c: orders.refund_on(c, order.order_id, at))

    after = db.read_now(lambda c: entitlements.get_on(c, ent.entitlement_id))
    assert after.state == entitlements.REVOKED
    assert after.ends_at == 0


def test_补时必须写理由(db, at):
    """没有理由的台账等于没有台账。"""
    user = make_user(db)
    ent = _buy(db, user, at=at)
    with pytest.raises(ValueError):
        db.write_now(lambda c: admin.compensate_on(
            c, ent.entitlement_id, clock.DAY, "   ", "boss", at))
    assert db.read_now(
        lambda c: entitlements.get_on(c, ent.entitlement_id)).ends_at == at + 30 * clock.DAY


def test_补时写进审计而且记了是谁做的(db, at):
    user = make_user(db)
    ent = _buy(db, user, at=at)
    db.write_now(lambda c: admin.compensate_on(
        c, ent.entitlement_id, clock.DAY, "上游故障", "boss@example.com", at))
    rows = db.read_now(lambda c: audit.for_target_on(c, ent.entitlement_id))
    assert rows and rows[0]["action"] == audit.COMPENSATE
    assert rows[0]["actor"] == "boss@example.com"
    # 秒数进台账原文（后台按天显示，但库里是秒）。
    assert "86400" in rows[0]["detail"]


# ---------------------------------------------------------------- 换号


def test_换号放旧座占新座(db, at):
    user = make_user(db)
    ent = _buy(db, user, at=at)
    assert db.read_now(lambda c: seats.seat_on(c, ent.entitlement_id)).account_id == ACCOUNT

    old = db.write_now(lambda c: admin.move_account_on(
        c, ent.entitlement_id, OTHER, "boss", at))

    assert old is not None and old.account_id == ACCOUNT
    now = db.read_now(lambda c: seats.seat_on(c, ent.entitlement_id))
    assert now.account_id == OTHER
    # 旧座上不该再留着一个活跃绑定。
    assert db.read_now(lambda c: allocate.occupants_on(c, ACCOUNT)) == 0


def test_换号要返回旧席位_调用方要拿去通知镜像(db, at):
    """**返回值要用掉。**

    镜像那边还记着「这条对话属于这个席位」。不通知它的话，下一个人买进
    这个号会看到这个人的对话——换号这条路上最严重的后果。
    """
    user = make_user(db)
    ent = _buy(db, user, at=at)
    old = db.write_now(lambda c: admin.move_account_on(
        c, ent.entitlement_id, OTHER, "boss", at))
    assert old.account_id and old.seat


def test_换号之后旧号上的对话变成只读(db, at):
    """人在新号上了，旧号上那些对话就不该还能往里发消息。"""
    from carpool import conversations
    user = make_user(db)
    ent = _buy(db, user, at=at)
    seat = db.read_now(lambda c: seats.seat_on(c, ent.entitlement_id))
    db.write_now(lambda c: conversations.claim_on(
        c, seat.account_id, seat.seat, "conv-1", at))

    db.write_now(lambda c: admin.move_account_on(
        c, ent.entitlement_id, OTHER, "boss", at))

    mode = db.read_now(lambda c: c.execute(
        "SELECT mode FROM conversations WHERE conv_id='conv-1'").fetchone()["mode"])
    assert mode == conversations.READONLY


def test_换到坐满的号会被拒(db, at):
    """`SoldOut` 而不是悄悄换回去：运营看到的是「这个号没位子」，
    而这正是他需要知道的。

    把 acc-2 坐满的办法是买一张**独享**：独享只能上空号，而 acc-1 上已经有人了，
    所以它落到 acc-2，那一辆车的上限就此变成 1（车上最小的车型），坐满。
    """
    user = make_user(db)
    ent = _buy(db, user, at=at)                     # 落在 acc-1
    other_user = make_user(db, "other@example.com")
    exclusive = offers.offer_id_of("plus", offers.EXCLUSIVE_SEATS, 30)
    _buy(db, other_user, offer_id=exclusive, at=at, txn="t2")

    assert db.read_now(lambda c: allocate.occupants_on(c, OTHER)) == 1
    with pytest.raises(SoldOut):
        db.write_now(lambda c: admin.move_account_on(
            c, ent.entitlement_id, OTHER, "boss", at))


# ---------------------------------------------------------------- 管理员


def test_管理员是另一张表_和乘客账号无关(db, at):
    """2026-10-17 改的：后台权限不再是一个 `users.is_admin` 标记。

    乘客账号就算有这个标记（存量数据里还有），也拿不到管理员身份——
    `admins.get_on` 只认 `admins` 表。
    """
    from carpool import admins
    user_id = make_user(db, "boss@example.com")
    db.write_now(lambda c: c.execute(
        "UPDATE users SET is_admin=1 WHERE user_id=?", (user_id,)))

    assert db.read_now(lambda c: admins.get_on(c, "boss@example.com")) is None

    admin_id = _admin(db, "boss")
    assert db.read_now(lambda c: admins.get_on(c, "boss")).admin_id == admin_id


def test_用户名不能重复(db, at):
    _admin(db, "boss")
    with pytest.raises(ValueError):
        _admin(db, "boss")


def test_停用之后登录不了_会话也立刻失效(db, at):
    """停用一个管理员要能立刻生效：手里那个开着的后台标签不能继续用。"""
    from carpool import admins
    admin_id = _admin(db, "boss")
    sid = db.write_now(lambda c: admins.session_create_on(
        c, admin_id, "UA", "ip", at))
    assert db.read_now(lambda c: admins.session_resolve_on(c, sid, at)) is not None

    db.write_now(lambda c: admins.set_status_on(c, admin_id, "disabled", at))

    assert db.read_now(lambda c: admins.verify_on(c, "boss", "pw123456")) is None
    assert db.read_now(lambda c: admins.session_resolve_on(c, sid, at)) is None


def test_重置密码踢掉原来的会话(db, at):
    from carpool import admins
    admin_id = _admin(db, "boss")
    sid = db.write_now(lambda c: admins.session_create_on(
        c, admin_id, "UA", "ip", at))

    db.write_now(lambda c: admins.set_password_on(c, admin_id, "newpw123", at))

    assert db.read_now(lambda c: admins.session_resolve_on(c, sid, at)) is None
    assert db.read_now(lambda c: admins.verify_on(c, "boss", "pw123456")) is None
    assert db.read_now(lambda c: admins.verify_on(c, "boss", "newpw123")) is not None


# ---------------------------------------------------------------- 封号


def test_封号顺手踢掉所有设备(db, at):
    """不吊销的话，他手里那个已经打开的页面还能用到会话过期——那是 30 天。"""
    from carpool import sessions
    user = make_user(db)
    db.write_now(lambda c: sessions.create_on(c, user, "UA", "ip", at))
    db.write_now(lambda c: sessions.create_on(c, user, "UA2", "ip", at))

    db.write_now(lambda c: admin.ban_on(c, user, "boss", banned=True, at=at))

    assert db.read_now(lambda c: users.get_on(c, user)).status == users.BANNED
    assert db.read_now(lambda c: sessions.devices_of_on(c, user, at)) == []


# ---------------------------------------------------------------- 商品与号


def test_改价和上下架都写审计(db, at):
    db.write_now(lambda c: admin.set_offer_on(
        c, MONTH, "boss", price_minor=9900, listed=False, at=at))

    row = next(r for r in db.read_now(lambda c: admin.offers_on(c))
               if r["offer_id"] == MONTH)
    assert row["price_minor"] == 9900
    assert row["listed"] == 0
    # `offers.get_on` 只答**在售的**商品，所以下架之后它就查不到了——
    # 这正是「下架」的意思：商品页不再列出它，下单也下不了。
    assert db.read_now(lambda c: offers.get_on(c, MONTH)) is None

    actions = [r["action"] for row in db.read_now(
        lambda c: audit.for_target_on(c, MONTH)) for r in [row]]
    assert audit.OFFER_PRICE in actions and audit.OFFER_LISTED in actions


def test_上架之后又能买了(db, at):
    """下架是可逆的，而「可逆」要能验：不然运营会不敢按那个按钮。"""
    db.write_now(lambda c: admin.set_offer_on(c, MONTH, "boss", listed=False, at=at))
    assert db.read_now(lambda c: offers.get_on(c, MONTH)) is None
    db.write_now(lambda c: admin.set_offer_on(c, MONTH, "boss", listed=True, at=at))
    assert db.read_now(lambda c: offers.get_on(c, MONTH)) is not None


def test_价格不能改成零(db, at):
    with pytest.raises(ValueError):
        db.write_now(lambda c: admin.set_offer_on(c, MONTH, "boss",
                                                  price_minor=0, at=at))


def test_下线的号不再发凭据(db, at):
    """这是「把号下线」这条动作的生效方式：镜像拿不到包就停用那个号，
    不需要重启。"""
    db.write_now(lambda c: accounts.put_credentials_on(
        c, ACCOUNT, session_token="tok", jar={"a": "b"}, at=at))
    assert db.read_now(lambda c: accounts.credentials_for_on(c, ACCOUNT))

    db.write_now(lambda c: admin.set_account_state_on(
        c, ACCOUNT, "paused", "boss", at))
    assert db.read_now(lambda c: accounts.credentials_for_on(c, ACCOUNT)) is None


def test_号池那一页会把待支付占位算进去(db, at):
    """占位不算的话，两次下单会把同一个位子卖两次——**第二个人付款时才会发现**。"""
    user = make_user(db)
    order = db.write_now(lambda c: orders.create_on(c, user, MONTH, at))

    # 后台按最新入池排序，分配器按最早入池挑号；不能假定首行就是占位账号。
    rows = db.read_now(lambda c: admin.pool_rows_on(c))
    row = next(r for r in rows if r["account"]["account_id"] == order.hold_account_id)
    assert sum(r["holds"] for r in rows) == 1
    assert row["holds"] == 1, "待支付的占位要单独数出来"
    assert row["cap"] == 3
    # **已坐和占位是两个数**：占位的人还没付款，运营看到的「已坐」不该把他算进去
    # （否则一辆空车看起来像坐了人）。而分座的时候占位**必须**算进去
    # （`allocate` 那边），否则同一个位子会被卖两次。
    assert row["occupants"] == 0


# ---------------------------------------------------------------- 补单


def test_补单开通权益而且流水号看得出是人工的(db, at):
    user = make_user(db)
    order = db.write_now(lambda c: orders.create_on(c, user, MONTH, at))

    paid = db.write_now(lambda c: admin.mark_paid_on(c, order.order_id,
                                                     "boss@example.com", at))

    assert paid.status == orders.PAID
    txn = db.read_now(lambda c: c.execute(
        "SELECT provider_txn FROM orders WHERE order_id=?",
        (order.order_id,)).fetchone()["provider_txn"])
    assert txn.startswith("manual:"), "对账时要一眼看出这是人工补的"
    assert db.read_now(
        lambda c: entitlements.find_on(c, user, "plus", 3)) is not None


def test_补单也写审计(db, at):
    user = make_user(db)
    order = db.write_now(lambda c: orders.create_on(c, user, MONTH, at))
    db.write_now(lambda c: admin.mark_paid_on(c, order.order_id, "boss@example.com", at))
    rows = db.read_now(lambda c: audit.for_target_on(c, order.order_id))
    assert any(row["action"] == audit.MARK_PAID for row in rows)


# ---------------------------------------------------------------- 审计


def test_审计只留三十天(db, at):
    db.write_now(lambda c: audit.record_on(c, "boss", "x", "y", "z", at))
    db.write_now(lambda c: audit.record_on(c, "boss", "x", "y", "z",
                                           at - 31 * clock.DAY))
    removed = db.write_now(lambda c: audit.purge_on(c, at))
    assert removed == 1


def test_审计按对象查得到(db, at):
    db.write_now(lambda c: audit.record_on(c, "boss", "a", "target-1", "", at))
    db.write_now(lambda c: audit.record_on(c, "boss", "b", "target-2", "", at))
    rows = db.read_now(lambda c: audit.for_target_on(c, "target-1"))
    assert len(rows) == 1 and rows[0]["detail"] == ""


# ---------------------------------------------------------------- 搜索


def test_搜用户时百分号不是通配符(db, at):
    """用户输入一个 `%` 不该列出全库——那是「搜索」变成「导出」的那一步。"""
    make_user(db, "a@example.com")
    make_user(db, "b@example.com")
    assert db.read_now(lambda c: admin.search_users_on(c, "%")) == []
    assert len(db.read_now(lambda c: admin.search_users_on(c, "example.com"))) == 2


def test_搜订单能按渠道流水号(db, at):
    user = make_user(db)
    order = db.write_now(lambda c: orders.create_on(c, user, MONTH, at))
    db.write_now(lambda c: orders.pay_on(c, order.order_id, "ali-987",
                                         order.amount_minor, at))
    found = db.read_now(lambda c: admin.search_orders_on(c, "ali-987"))
    assert len(found) == 1 and found[0].order_id == order.order_id


def test_总览的数字是真的(db, at):
    user = make_user(db)
    order = db.write_now(lambda c: orders.create_on(c, user, MONTH, at))
    db.write_now(lambda c: orders.pay_on(c, order.order_id, "ali-1",
                                         order.amount_minor, at))
    db.write_now(lambda c: ops.enqueue_on(c, ops.AMOUNT_MISMATCH, order.order_id,
                                          "x", at))
    stats = db.read_now(lambda c: admin.overview_on(c, at))
    assert stats["ops_open"] == 1
    assert stats["paid_today"] == 1
    assert stats["revenue_today"] == order.amount_minor

    # **退掉的钱不算营业额。** 这是给老板看的那个数字，算错的是最容易被追问的。
    db.write_now(lambda c: orders.refund_on(c, order.order_id, at))
    after = db.read_now(lambda c: admin.overview_on(c, at))
    assert after["revenue_today"] == 0
    assert after["paid_today"] == 1, "付款笔数照记——那笔钱确实收过"
    assert stats["users"] == 1
    assert stats["accounts_active"] == 2
    assert stats["seats_held"] == 1


def test_待办能关掉(db, at):
    entry = db.write_now(lambda c: ops.enqueue_on(
        c, ops.AMOUNT_MISMATCH, "o_1", "金额不符", at))
    assert len(db.read_now(lambda c: ops.open_on(c))) == 1
    db.write_now(lambda c: ops.close_on(c, entry, "boss@example.com", "done", at))
    assert db.read_now(lambda c: ops.open_on(c)) == []


def test_出口和它的号数(db, at):
    egress_id = db.write_now(lambda c: admin.add_egress_on(
        c, "socks5://1.2.3.4:1080", "日本一", 3, "boss", at))
    db.write_now(lambda c: admin.set_account_egress_on(c, ACCOUNT, egress_id,
                                                       "boss", at))
    rows = db.read_now(lambda c: admin.egress_rows_on(c))
    assert rows[0]["used"] == 1
    assert db.read_now(lambda c: accounts.get_on(c, ACCOUNT))["egress_id"] == egress_id


def test_席位是两张表的事_换号不重复占座(db, at):
    """换号之后旧绑定是 released、新绑定是 active——同一张权益不该同时占两个座。"""
    user = make_user(db)
    ent = _buy(db, user, at=at)
    db.write_now(lambda c: admin.move_account_on(c, ent.entitlement_id, OTHER,
                                                 "boss", at))
    rows = db.read_now(lambda c: c.execute(
        "SELECT state FROM seat_bindings WHERE entitlement_id=? ORDER BY id",
        (ent.entitlement_id,)).fetchall())
    assert [row["state"] for row in rows] == [seatmod.RELEASED, seatmod.ACTIVE]


def test_换回来之后那条对话重新可写(db, at):
    """换号那条规则的另一半，也是「换过去再换回来」这个真实动作的另一半。

    只做「旧号标只读」这一半的话，管理员把一个人换过去再换回来（真做得到），
    他那些对话就永远停在只读上——而他其实正坐在那辆车上。只读历史页是按
    **绑定**判「这条在不在他现在这辆车上」的，所以页面会说「可以继续聊」，
    而库里的 `mode` 说只读：同一件事，两个答案。
    """
    from carpool import conversations
    user = make_user(db)
    ent = _buy(db, user, at=at)

    def on(account_id, conv_id):
        """这个号上新开一条对话（= 他在那辆车上说过话）。"""
        db.write_now(lambda c: conversations.claim_on(c, account_id, "seat-1", conv_id, at=at))
        return conv_id

    def move(to):
        db.write_now(lambda c: admin.move_account_on(
            c, ent.entitlement_id, to, "boss@example.com", at=at))

    def mode_of(conv_id):
        return db.read_now(lambda c: c.execute(
            "SELECT mode FROM conversations WHERE conv_id=?", (conv_id,)).fetchone()[0])

    first = on(ACCOUNT, "c-first")
    move(OTHER)
    second = on(OTHER, "c-second")
    move(ACCOUNT)

    assert mode_of(second) == "readonly", "换走时那个号上的那条要变只读"
    assert mode_of(first) == "writable", "换回来之后这条重新可写"


def test_扫描分类不能把根路径当前缀():
    """`/` 在「我们自己的页面」那张表里，而**每个路径都以 `/` 开头**。

    第一版就是拿整张表去 `startswith`，于是「所有路径都是我们的页面」——440 条
    机器人扫描全部掉进了「要看」，而那一堆的意义正是**别让它们混进来**。
    """
    from carpool.launch_sweep import _is_ours

    assert _is_ours("/") is True
    assert _is_ours("/store") is True
    assert _is_ours("/dashboard/anything") is True, "我们的页面底下也是我们的"
    assert _is_ours("/config/config.js") is False
    assert _is_ours("/wp-content/debug.log") is False
    assert _is_ours("/administrator/components/x.xml") is False


def test_扫描分类里文件形状的尾巴也是扫描():
    """上线后真的漏过：`/admin/.env`。

    `/admin` 在我们的前缀表里，于是这条 404 被算成「我们的页面出了问题」，
    进了「要看」——而它其实是有人在探后台的 `.env`。前缀表管不了这件事：
    **前缀之下的那一段可以是任何东西**，所以我们改问「最后一段长得像不像文件」。
    """
    from carpool.launch_sweep import _is_scan

    def row(detail):
        return {"detail": detail}

    assert _is_scan(row("GET /admin/.env → 404")) is True
    assert _is_scan(row("GET /admin/backup.sqlite → 404")) is True
    assert _is_scan(row("GET /static/../secrets.env → 404")) is True

    # 我们自己的页面 404 仍然进「要看」——它不是扫描。
    assert _is_scan(row("GET /about → 404")) is False
    # **我们自己发布的文件页不许被当成扫描**：`/robots.txt` 长着文件的形状，
    # 而它 404 了正是最该看的一条。
    assert _is_scan(row("GET /robots.txt → 404")) is False
    assert _is_scan(row("GET /sitemap.xml → 404")) is False
    # 不是 404 的，问都不问这句。
    assert _is_scan(row("GET /admin/.env → 500")) is False


def test_走查车在收场之后仍然认得出来(db, capsys):
    """收场（`stage_acceptance clean`）会**删掉铺出来的席位**，而席位是第一版
    唯一的线索——清理之后一个走查车都认不出来。

    2026-10-16 实测的后果：36 小时里 12 条 `upstream 400` 与 3 条 `upstream 403`
    全部出在走查车上，却全掉进了「要看」。留下的痕迹另一半是**对话**：它不随
    收场删除。所以两条路一起走。
    """
    from carpool import launch_sweep, requestlog, users

    car = "d6450452-cf5f-4e08-b936-3affcce4b568"
    uid = db.write_now(lambda c: users.create_on(
        c, "walk-x@chatshare.invalid", "pw", at=1000))
    # **只留对话，不留席位**——收场之后就是这个样子。
    db.write_now(lambda c: c.execute(
        """INSERT INTO conversations(conv_id, user_id, account_id, seat, title,
                                     mode, created_at, last_seen_at)
           VALUES ('conv-1', ?, ?, 'seat-1', '', 'writable', 1000, 1000)""",
        (uid, car)))
    db.write_now(lambda c: requestlog.record_on(
        c, "mirror", "chat.send", False, actor=car, detail="upstream 400"))

    launch_sweep.sweep(str(db.path), window=10 ** 9)
    out = capsys.readouterr().out
    assert "走查账号的流量：1 条" in out, out
    assert "—— 要看 ——：0 条" in out, out
