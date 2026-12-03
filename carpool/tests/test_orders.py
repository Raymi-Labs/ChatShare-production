"""订单与权益：钱和时间的规则。

这些是最该有测试的地方。钱算错了用户会发现，时间算错了用户也会发现，
而两者都很难事后补救。
"""
from __future__ import annotations

import pytest

from carpool import allocate, clock, entitlements, offers, orders, seats, users
from carpool.errors import Conflict, Denied, PaymentRejected, SoldOut
from tests.conftest import add_account, make_user

MONTH = offers.offer_id_of("plus", 3, 30)
WEEK = offers.offer_id_of("plus", 3, 7)

ACCOUNT = "acc-1"


@pytest.fixture(autouse=True)
def _pool(db):
    """池子里有一个号。

    这一份测试问的是钱和时间——到期怎么算、退款怎么退——而这些问题在
    多号之后都要经过一个号才走得到。号本身的行为（挑谁、装几个）
    在 `test_allocate` 里单独测。
    """
    add_account(db, ACCOUNT)


def _buy(db, user_id, offer_id=MONTH, at=None, txn="t1"):
    """下单并付款，返回权益。"""
    def job(conn):
        order = orders.create_on(conn, user_id, offer_id, at)
        orders.pay_on(conn, order.order_id, txn, order.amount_minor, at)
        return entitlements.find_on(conn, user_id, order.tier, order.seats)
    return db.write_now(job)


def test_买了就能用_到期时间是付款时加天数(db, at):
    user = make_user(db)
    ent = _buy(db, user, at=at)
    assert ent.usable(at)
    assert ent.ends_at == at + 30 * clock.DAY
    # 保留期 3 天，PRD 04 定的统一值（旧系统按时长分 1/3/6 天）。
    assert ent.retained_until == ent.ends_at + 3 * clock.DAY


def test_没到期就续费_从原到期日往后加_早续不吃天数(db, at):
    """这是 `max(ends_at, paid_at)` 的前一半。

    用户买了 30 天，第 10 天就来续 30 天。他应该拿到 60 天，
    而不是「从今天起 30 天」——那样他白送了 20 天。
    """
    user = make_user(db)
    first = _buy(db, user, at=at)
    renewed_at = at + 10 * clock.DAY
    ent = _buy(db, user, at=renewed_at, txn="t2")
    assert ent.entitlement_id == first.entitlement_id, "续费应该动同一张权益"
    assert ent.ends_at == at + 60 * clock.DAY, "早续不该吃掉剩余天数"


def test_已到期再续费_从付款时重新起算(db, at):
    """`max` 的后一半，而且这是 PRD R1 明确确认过的方向。

    「10 月 1 日到期，10 月 3 日续 30 天，用到 11 月 2 日」——
    不是从 10 月 1 日接续到 10 月 31 日。
    """
    user = make_user(db)
    _buy(db, user, at=at)
    late = at + 31 * clock.DAY            # 到期后一天
    ent = _buy(db, user, at=late, txn="t2")
    assert ent.ends_at == late + 30 * clock.DAY


def test_保留期内续费_回到原席位(db, at):
    """保留期存在的全部意义：位子还是他的。"""
    user = make_user(db)
    ent = _buy(db, user, at=at)
    seat_before = db.read_now(lambda c: seats.seat_of(c, ent.entitlement_id))

    # 到期，进保留期
    expired_at = ent.ends_at + clock.HOUR
    db.write_now(lambda c: entitlements.settle_expiries_on(c, expired_at))
    state = db.read_now(lambda c: c.execute(
        "SELECT state FROM seat_bindings WHERE entitlement_id=?",
        (ent.entitlement_id,)).fetchone()["state"])
    assert state == seats.RETAINED, "到期后位子该是保留，不是放掉"

    renewed = _buy(db, user, at=expired_at, txn="t2")
    seat_after = db.read_now(lambda c: seats.seat_of(c, renewed.entitlement_id))
    assert seat_after == seat_before, "保留期内续费没有回到原席位"


def test_后台任务还没跑就续费_照样回到原席位(db, at):
    """**不先调 `settle_expiries_on`** ——这正是真实世界的样子。

    后台任务 60 秒一轮，而用户可以在到期后的任何一刻回来续费。
    上一条测试先把到期结算跑了一遍，所以它没覆盖「权益已经过期、
    但席位还挂在 active 上」这个窗口。

    真机走到这里才发现：那个窗口里续费会分到一个**新席位**，
    而用户所有的对话都在旧席位上——他看到的是一个空的 ChatGPT。
    """
    user = make_user(db)
    ent = _buy(db, user, at=at)
    seat_before = db.read_now(lambda c: seats.seat_of(c, ent.entitlement_id))

    renewed = _buy(db, user, at=ent.ends_at + clock.HOUR, txn="t2")
    seat_after = db.read_now(lambda c: seats.seat_of(c, renewed.entitlement_id))
    assert seat_after == seat_before, "后台任务没跑的时候续费，席位被换掉了"
    assert db.read_now(lambda c: allocate.occupants_on(c, ACCOUNT)) == 1, "只该占一个座"


def test_重算把权益判成到期时_席位同时转成保留(db, at):
    """席位表要和权益状态对得上，**在重算的那一刻**，不等后台任务。

    重算可以在任何时刻发生（退款、续费付款到达），而后台任务是 60 秒一轮，
    并且它的第一步只看 `state=active` 的权益——重算已经写过 `expired` 之后，
    **它再也不会来收这一条**，席位就永远停在 `active`。

    停在 active 的后果今天只是账本在说谎（`seat_bindings` 的全部价值就是
    「他为什么坐这里」永远答得出来，而一个到期的人显示成在用是答错了）。
    这条规则本身是真机上那个 bug 的一半——另一半在 `extend_on`，
    由上面那条测试钉住。
    """
    user = make_user(db)
    ent = _buy(db, user, at=at)

    def expire(conn):
        conn.execute("UPDATE orders SET paid_at=paid_at-?",
                     (31 * clock.DAY,))
        return entitlements._apply_replay(conn, ent.entitlement_id, at)

    after = db.write_now(expire)
    assert after.state == entitlements.EXPIRED

    state = db.read_now(lambda c: c.execute(
        "SELECT state FROM seat_bindings WHERE entitlement_id=?",
        (ent.entitlement_id,)).fetchone()["state"])
    assert state == seats.RETAINED, "权益到期了，席位还记在「在用」上"


def test_保留期过了_位子放出来给别人(db, at):
    user = make_user(db)
    ent = _buy(db, user, at=at)
    # 保留期结束之后
    after = ent.retained_until + clock.HOUR
    db.write_now(lambda c: entitlements.settle_expiries_on(c, after))
    assert db.read_now(lambda c: allocate.occupants_on(c, ACCOUNT)) == 0, "保留期结束后位子该全部放出来"


def test_放座要说出放的是哪个席位_否则镜像不知道该忘掉谁(db, at):
    """席位号必须回传给调用方。

    镜像有一张「哪条对话属于哪个席位」的表。位子卖给下一个人之前，
    上一个人的内容必须从那张表里清掉——否则新乘客打开聊天看到的是
    陌生人的对话。真机上实测到过这个状态（三个人退出之后，
    `seats.json` 里 seat-2/seat-3 各自还 owns 一条对话）。

    通知本身在事务外面发（那是一次网络往返），所以这里只钉住
    **「放了哪个号上的哪个席位」这个事实有没有被说出来**——账号也要说，
    因为席位号在每个号上都存在，只说 `seat-1` 的话镜像不知道清谁。
    """
    user = make_user(db)
    ent = _buy(db, user, at=at)
    seat = db.read_now(lambda c: seats.seat_of(c, ent.entitlement_id))

    _, freed = db.write_now(
        lambda c: entitlements.settle_expiries_on(c, ent.retained_until + clock.HOUR))
    assert [(found.account_id, found.seat) for found in freed] == [(ACCOUNT, seat)], \
        f"放座没有说清是哪个号上的席位：{freed}"

    # 还在保留期内的那一轮不该说放了任何座。
    user2 = make_user(db, "b@example.com")
    ent2 = _buy(db, user2, at=at, txn="t2")
    _, freed2 = db.write_now(
        lambda c: entitlements.settle_expiries_on(c, ent2.ends_at + clock.HOUR))
    assert freed2 == [], "保留期内不该放座"


def test_三个席位卖满就售罄_第四个人买不了(db, at):
    """售罄必须在**下单**这一步挡住，不是付款之后。

    PRD Q44 推翻了「先付款再分配」，因为那会产生「已付款、等待分配」——
    一种只能人工逐单处理的状态。
    """
    for n in range(3):
        _buy(db, make_user(db, f"u{n}@example.com"), at=at, txn=f"t{n}")
    assert db.read_now(lambda c: allocate.occupants_on(c, ACCOUNT)) == 3

    fourth = make_user(db, "u4@example.com")
    with pytest.raises(SoldOut):
        db.write_now(lambda c: orders.create_on(c, fourth, MONTH, at))


def test_待支付的订单也占座_防止并发超卖(db, at):
    """三个人同时下单，第四个人不该还能下单——哪怕前三个都没付钱。"""
    for n in range(3):
        user = make_user(db, f"u{n}@example.com")
        db.write_now(lambda c: orders.create_on(c, user, MONTH, at))
    assert db.read_now(lambda c: allocate.occupants_on(c, ACCOUNT)) == 3, "待支付订单没有占座"

    with pytest.raises(SoldOut):
        user = make_user(db, "u4@example.com")
        db.write_now(lambda c: orders.create_on(c, user, MONTH, at))


def test_订单十五分钟后关闭_位子放回去(db, at):
    user = make_user(db)
    db.write_now(lambda c: orders.create_on(c, user, MONTH, at))
    assert db.read_now(lambda c: allocate.occupants_on(c, ACCOUNT)) == 1

    # 差一秒还不关
    db.write_now(lambda c: orders.close_expired_on(c, at + orders.PENDING_SECONDS - 1))
    assert db.read_now(lambda c: allocate.occupants_on(c, ACCOUNT)) == 1, "还没到 15 分钟就关了"

    db.write_now(lambda c: orders.close_expired_on(c, at + orders.PENDING_SECONDS))
    assert db.read_now(lambda c: allocate.occupants_on(c, ACCOUNT)) == 0, "到 15 分钟没关，位子没放回去"


def test_同一笔流水重复回调_只开通一次(db, at):
    """渠道重发回调是常态，不是异常。"""
    user = make_user(db)

    def job(conn):
        order = orders.create_on(conn, user, MONTH, at)
        orders.pay_on(conn, order.order_id, "same-txn", order.amount_minor, at)
        # 再来一次，同一笔流水
        orders.pay_on(conn, order.order_id, "same-txn", order.amount_minor,
                      at + clock.MINUTE)
        return entitlements.find_on(conn, user, "plus", 3)

    ent = db.write_now(job)
    assert ent.ends_at == at + 30 * clock.DAY, "重复回调把天数加了两次"


def test_金额不符_拒绝而且不开通(db, at):
    """钱可能真的收了，所以不能当成「付款失败」静默忽略——要抛出来转人工。"""
    user = make_user(db)

    def job(conn):
        order = orders.create_on(conn, user, MONTH, at)
        orders.pay_on(conn, order.order_id, "t", order.amount_minor - 1, at)

    with pytest.raises(PaymentRejected):
        db.write_now(job)
    assert db.read_now(lambda c: entitlements.find_on(c, user, "plus", 3)) is None


def test_关单之后钱到了_仍然开通(db, at):
    """易支付不会把超时传给渠道，用户的收款页可能还开着。

    钱到了就得开通——让用户付了钱拿不到东西是最不能接受的那一种失败。
    """
    user = make_user(db)

    def job(conn):
        order = orders.create_on(conn, user, MONTH, at)
        orders.close_expired_on(conn, at + orders.PENDING_SECONDS)
        late = at + orders.PENDING_SECONDS + clock.MINUTE
        orders.pay_on(conn, order.order_id, "t", order.amount_minor, late)
        return entitlements.find_on(conn, user, "plus", 3), late

    ent, late = db.write_now(job)
    assert ent is not None, "关单后付款没有开通"
    assert ent.ends_at == late + 30 * clock.DAY, "应该从实际付款时起算"


def test_到期即停_保留期内也不能用(db, at):
    """保留期保留的是**位子**，不是使用权。PRD 04：到期立即停止聊天访问。"""
    user = make_user(db)
    ent = _buy(db, user, at=at)
    in_retention = ent.ends_at + clock.HOUR
    assert ent.in_retention(in_retention)
    assert not ent.usable(in_retention), "保留期内不该还能用"


def test_保留期内的位子算占用_不能卖给别人(db, at):
    """保留期保留的是位子，所以这段时间里它**不是空位**。

    不算占用的后果很具体：把一个还能续费回来的人的位子卖给了第四个人，
    而他回来续费时车已经满了——而我们承诺过「续费回到原席位」。

    这一条是变异测试补出来的：`HELD` 去掉 `RETAINED` 之后，
    原有 13 条测试全部照过，而保留期内的位子会被当成空位卖掉。
    """
    first_user = make_user(db, "u0@example.com")
    first = _buy(db, first_user, at=at, txn="t0")
    for n in (1, 2):
        _buy(db, make_user(db, f"u{n}@example.com"), at=at, txn=f"t{n}")
    assert db.read_now(lambda c: allocate.occupants_on(c, ACCOUNT)) == 3

    # 让第一张到期，进保留期
    in_retention = first.ends_at + clock.HOUR
    db.write_now(lambda c: entitlements.settle_expiries_on(c, in_retention))

    assert db.read_now(lambda c: allocate.occupants_on(c, ACCOUNT)) == 3, "保留期内的位子被当成空位了"
    with pytest.raises(SoldOut):
        fourth = make_user(db, "u4@example.com")
        db.write_now(lambda c: orders.create_on(c, fourth, MONTH, in_retention))


def test_同一秒两笔订单_重算结果稳定(db, at):
    """付款回调可能批量到达，两笔订单的 paid_at 相同。

    这时按随机 id 排序会让**重算两次得到不同结果**，而结果会漂移这件事
    比「顺序不是最优」严重得多——对账会永远对不上。
    """
    user = make_user(db)

    def job(conn):
        first = orders.create_on(conn, user, WEEK, at)
        orders.pay_on(conn, first.order_id, "a", first.amount_minor, at)
        second = orders.create_on(conn, user, WEEK, at)
        orders.pay_on(conn, second.order_id, "b", second.amount_minor, at)
        ent = entitlements.find_on(conn, user, "plus", 3)
        # 同一个事务里重算两次，结果必须一致
        return (entitlements.replay_on(conn, ent.entitlement_id),
                entitlements.replay_on(conn, ent.entitlement_id))

    first_run, second_run = db.write_now(job)
    assert first_run == second_run, "同一秒的订单让重算结果漂移了"
    assert first_run[0] == at + 14 * clock.DAY, "两张 7 天票应该是 14 天"


# ---------------------------------------------------------------- 退款重算

def test_refunding_one_of_two_orders_shrinks_the_expiry(db, at):
    """退掉中间那一笔，到期时间缩回只算剩下的那笔。

    这是「从流水重算」这个设计的全部理由：用 UPDATE 减 30 天答不对
    「退掉第一笔之后应该是几号」——正确答案是「只拿第二笔重新走一遍」。
    """
    user = make_user(db)
    _buy(db, user, at=at, txn="t1")                   # 30 天
    later = at + 5 * clock.DAY
    _buy(db, user, at=later, txn="t2")                # 再 30 天，从第一笔的到期日接着算
    ent = db.read_now(lambda c: entitlements.of_user_on(c, user)[0])
    assert ent.ends_at == at + 60 * clock.DAY

    first = db.read_now(lambda c: orders.of_user_on(c, user)[-1])
    db.write_now(lambda c: orders.refund_on(c, first.order_id, later))
    ent = db.read_now(lambda c: entitlements.of_user_on(c, user)[0])
    assert ent.ends_at == later + 30 * clock.DAY, "退掉一笔后到期时间没有重算"


def test_refunding_everything_revokes_it_and_frees_the_seat(db, at):
    user = make_user(db)
    _buy(db, user, at=at, txn="t1")
    order = db.read_now(lambda c: orders.of_user_on(c, user)[0])
    ent = db.read_now(lambda c: entitlements.of_user_on(c, user)[0])
    assert db.read_now(lambda c: seats.seat_of(c, ent.entitlement_id)) is not None

    refunded, released = db.write_now(lambda c: orders.refund_on(c, order.order_id, at))
    assert released is not None, "退干净了却没有把席位放出来"
    ent = db.read_now(lambda c: entitlements.get_on(c, ent.entitlement_id))
    assert ent.state == entitlements.REVOKED
    assert db.read_now(lambda c: seats.seat_of(c, ent.entitlement_id)) is None
    assert db.read_now(lambda c: allocate.occupants_on(c, ACCOUNT)) == 0


def test_a_refund_is_idempotent(db, at):
    """同一笔退两次不能退掉两份时长——第二遍必须什么都不做。"""
    user = make_user(db)
    _buy(db, user, at=at, txn="t1")
    _buy(db, user, at=at + clock.DAY, txn="t2")
    first = db.read_now(lambda c: orders.of_user_on(c, user)[-1])
    db.write_now(lambda c: orders.refund_on(c, first.order_id, at))
    once = db.read_now(lambda c: entitlements.of_user_on(c, user)[0]).ends_at

    db.write_now(lambda c: orders.refund_on(c, first.order_id, at + 100))
    twice = db.read_now(lambda c: entitlements.of_user_on(c, user)[0]).ends_at
    assert once == twice

    # 到期时间天然幂等（重算只看「有没有退款」），但**退款时间是业务数据**：
    # 客服和审计要看的是「这笔是哪天退的」。第二次调用不许把它改成今天。
    stamp = db.read_now(lambda c: c.execute(
        "SELECT refunded_at FROM orders WHERE order_id=?",
        (first.order_id,)).fetchone()["refunded_at"])
    assert stamp == at, "第二次退款把退款时间改了"


def test_an_unpaid_order_cannot_be_refunded(db, at):
    """没收到钱就没有钱可退，而「退款」这条路径上任何含糊都会变成真的损失。"""
    user = make_user(db)
    order = db.write_now(lambda c: orders.create_on(c, user, MONTH, at))
    with pytest.raises(Denied):
        db.write_now(lambda c: orders.refund_on(c, order.order_id, at))


# ------------------------------------------------- 退款处理中（标记，不动账）

def test_标记退款处理中之后账一点都不动(db, at):
    """标记是**给用户看的进度**，不是资金指令。

    这一条钉的就是这件事：标记之后到期时间、席位、订单状态全都不许变。
    一变，一个没谈成的退款就已经把用户的服务停掉了。
    """
    user = make_user(db)
    _buy(db, user, at=at, txn="t1")
    order = db.read_now(lambda c: orders.of_user_on(c, user)[0])
    ent = db.read_now(lambda c: entitlements.of_user_on(c, user)[0])

    later = at + clock.DAY
    marked = db.write_now(lambda c: orders.claim_refund_on(c, order.order_id, later))
    assert marked.refund_state == "claimed"
    assert marked.refunded_at == 0, "标记不该写成已退款"

    after = db.read_now(lambda c: entitlements.get_on(c, ent.entitlement_id))
    assert after.ends_at == ent.ends_at, "标记动了到期时间"
    assert after.state == ent.state
    assert db.read_now(lambda c: seats.seat_of(c, ent.entitlement_id)) is not None, \
        "标记把席位放掉了"
    assert db.read_now(lambda c: allocate.occupants_on(c, ACCOUNT)) == 1


def test_标记是幂等的_第二次不刷新那个时间(db, at):
    """客服连点两下不该让「退款从哪天开始」往后漂。"""
    user = make_user(db)
    _buy(db, user, at=at, txn="t1")
    order = db.read_now(lambda c: orders.of_user_on(c, user)[0])
    db.write_now(lambda c: orders.claim_refund_on(c, order.order_id, at))
    again = db.write_now(lambda c: orders.claim_refund_on(c, order.order_id, at + 500))
    assert again.refund_claimed_at == at


def test_已退款的订单不能再标记(db, at):
    user = make_user(db)
    _buy(db, user, at=at, txn="t1")
    order = db.read_now(lambda c: orders.of_user_on(c, user)[0])
    db.write_now(lambda c: orders.refund_on(c, order.order_id, at))
    with pytest.raises(Denied):
        db.write_now(lambda c: orders.claim_refund_on(c, order.order_id, at + 1))


def test_没付款的订单不能标记(db, at):
    user = make_user(db)
    order = db.write_now(lambda c: orders.create_on(c, user, MONTH, at))
    with pytest.raises(Denied):
        db.write_now(lambda c: orders.claim_refund_on(c, order.order_id, at))


def test_标记可以撤销_用户的页面恢复原样(db, at):
    """误点要能收回来，否则唯一的办法是把这笔真的退掉。"""
    user = make_user(db)
    _buy(db, user, at=at, txn="t1")
    order = db.read_now(lambda c: orders.of_user_on(c, user)[0])
    db.write_now(lambda c: orders.claim_refund_on(c, order.order_id, at))
    back = db.write_now(lambda c: orders.unclaim_refund_on(c, order.order_id))
    assert back.refund_state == ""
    assert back.refund_claimed_at == 0


def test_已退款的订单标记撤不掉(db, at):
    """撤掉标记不该有办法把「已退款」这条事实抹掉——那条轴由 refunded_at 说了算。"""
    user = make_user(db)
    _buy(db, user, at=at, txn="t1")
    order = db.read_now(lambda c: orders.of_user_on(c, user)[0])
    db.write_now(lambda c: orders.refund_on(c, order.order_id, at))
    with pytest.raises(Denied):
        db.write_now(lambda c: orders.unclaim_refund_on(c, order.order_id))
    still = db.read_now(lambda c: orders.get_on(c, order.order_id))
    assert still.refund_state == "refunded"


def test_已退款压过处理中的标记(db, at):
    """标记之后把钱退了：用户看到的必须是「已退款」，不是「退款中」。"""
    user = make_user(db)
    _buy(db, user, at=at, txn="t1")
    order = db.read_now(lambda c: orders.of_user_on(c, user)[0])
    db.write_now(lambda c: orders.claim_refund_on(c, order.order_id, at))
    done, _ = db.write_now(lambda c: orders.refund_on(c, order.order_id, at + 60))
    assert done.refund_state == "refunded"


def test_付款兑现的是订单上写的那一对号和位子(db, at):
    """`pay_on` 绑的是订单上的 `hold_account_id` / `hold_seat`，不是「再挑一个」。

    用户下单时看到的是**一个具体的位子**，而付款和下单之间隔着 15 分钟。
    这 15 分钟里重新挑一次，他拿到的可能是另一个号上的另一个席位——
    而席位号决定了他看得到谁的对话。所以兑现，不重挑。

    这里把订单上的占位直接改成一对指定的值，就是为了让「兑现」和
    「重挑」给出**不同的答案**：重挑会选最早入池的 acc-1/seat-1。
    """
    add_account(db, "acc-2", at=at + 1000)
    user = make_user(db)
    order = db.write_now(lambda c: orders.create_on(c, user, MONTH, at))
    db.write_now(lambda c: c.execute(
        "UPDATE orders SET hold_account_id='acc-2', hold_seat='seat-1'"
        " WHERE order_id=?", (order.order_id,)))

    db.write_now(lambda c: orders.pay_on(c, order.order_id, "t1",
                                         order.amount_minor, at))
    ent = db.read_now(lambda c: entitlements.find_on(c, user, "plus", 3))
    found = db.read_now(lambda c: seats.seat_on(c, ent.entitlement_id))
    assert (found.account_id, found.seat) == ("acc-2", "seat-1")
    assert found.binding_id

    # 占位清掉了，否则它会被当成「还有一笔待支付占着座」。
    after = db.read_now(lambda c: orders.get_on(c, order.order_id))
    assert (after.hold_account_id, after.hold_seat) == ("", "")


def test_保留期按本次购买的时长(db, at):
    """买 7 天留 1 天、买 30 天留 3 天、买 90 天留 6 天（`docs/PRICING.md` 那张表）。

    2026-10-14 有过一版「新订单统一 3 天」，2026-10-15 用户要求恢复成这张表：
    买 90 天的人到期后应该有更多缓冲回去续费，而不是和 7 天卡一样只有 1 天。
    """
    for days, expected in ((7, 1), (30, 3), (90, 6)):
        user = make_user(db, f"u{days}@example.com")
        ent = _buy(db, user, offer_id=offers.offer_id_of("plus", 3, days), at=at,
                   txn=f"t{days}")
        assert ent.retained_until - ent.ends_at == expected * clock.DAY, days


def test_换一个时长续费_保留期跟着最近这一笔(db, at):
    """保留期是**最近那一笔**的属性：它决定了现在这个到期时间。

    跟着最早那笔走的话，先买 7 天再续 90 天的人只拿到 1 天缓冲——
    而他刚刚才买了三个月。
    """
    user = make_user(db)
    week = offers.offer_id_of("plus", 3, 7)
    quarter = offers.offer_id_of("plus", 3, 90)

    first = _buy(db, user, offer_id=week, at=at)
    assert first.retained_until - first.ends_at == clock.DAY

    renewed = _buy(db, user, offer_id=quarter, at=at + 2 * clock.DAY, txn="t2")
    assert renewed.entitlement_id == first.entitlement_id, "续费该动同一张权益"
    assert renewed.retained_until - renewed.ends_at == 6 * clock.DAY


def test_表外的时长给一个不比谁短的保留期(db, at):
    """迁移来的旧订单可能有别的时长。给 0 天会把一个还能续费回来的人挤出去，
    所以兜底取 3 天——保守的方向是多留一会儿。"""
    assert entitlements.retention_days(15) == 3
    assert entitlements.retention_days(0) == 3


def test_退款之后保留期按剩下的那笔算(db, at):
    """退款走的是同一条重算路径，所以「退掉 7 天那笔、只剩 90 天那笔」之后，
    缓冲期应该回到 6 天。写死一个常量就答不对这个问题。"""
    user = make_user(db)
    week = offers.offer_id_of("plus", 3, 7)
    quarter = offers.offer_id_of("plus", 3, 90)
    first = _buy(db, user, offer_id=week, at=at)
    renewed = _buy(db, user, offer_id=quarter, at=at + clock.HOUR, txn="t2")
    assert renewed.retained_until - renewed.ends_at == 6 * clock.DAY

    # 退掉 90 天那笔，只剩 7 天那笔：缓冲期该从 6 天缩回 1 天。
    quarter_order = db.read_now(lambda c: next(
        o for o in orders.of_user_on(c, user) if o.days == 90))
    db.write_now(lambda c: orders.refund_on(c, quarter_order.order_id, at))
    after = db.read_now(lambda c: entitlements.get_on(c, renewed.entitlement_id))
    assert after.retained_until - after.ends_at == clock.DAY, "只剩 7 天那笔了"
