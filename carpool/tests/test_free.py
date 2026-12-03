"""免费席位：一个人领一次、不用钱、和付费车队互不串门。

免费这一段是**产品的地基**而不是附赠：池子里那 17 个 Free 号不是拿来卖的，
是给还没付钱的人用的。它们领不出去，就等于 17 个号一个都动不起来。

所以这里要钉住四件事，每一件错了都不会当场报错，只会在几天后变成
「免费的人拿到了付费的号」或者「一个人占了两个位子」：

  * 票是真的 —— 它走的是和付费票完全同一条到期重算路径（一个 `days=3650`、
    金额 0 的订单），不是一条特批的旁路；
  * 一人一个，而且**手里有能用的付费票的人不给领**（他在占别人的位子）；
  * 免费车队和付费车队互不串门（`purpose` 那一条）；
  * 领不到的时候**什么都不写**（先占座后开票）。
"""
from __future__ import annotations

import pytest
from carpool.errors import Denied, SoldOut

from carpool import allocate, clock, entitlements, free, offers, orders, seats
from tests.conftest import add_account, make_user

# 免费车队的号：tier 和 purpose 两列**都**要是 free。
# 只改一列是这类改动最典型的错法——`_candidates` 按两列一起筛，
# 而写错的那一半在单侧测试里看不出来。
FREE_ACCOUNT = "acc-free"
PAID_ACCOUNT = "acc-paid"

MONTH = offers.offer_id_of("plus", 3, offers.DEFAULT_DAYS)


@pytest.fixture(autouse=True)
def _two_fleets(db):
    """两条车队都在池子里。付费的那个号在场是为了证明**免费的人不会上去**。"""
    add_account(db, PAID_ACCOUNT, tier="plus", purpose="paid")
    add_account(db, FREE_ACCOUNT, tier="free", purpose="free")


def _claim(db, user_id: str, at: int | None = None) -> entitlements.Entitlement:
    at = clock.now() if at is None else at
    return db.write_now(lambda conn: free.claim_on(conn, user_id, at))


def _buy_paid(db, user_id: str, at: int):
    """买一张付费票（用来摆出「他手里已经有能用的票」这个局面）。"""
    def job(conn):
        order = orders.create_on(conn, user_id, MONTH, at)
        orders.pay_on(conn, order.order_id, "t-paid", order.amount_minor, at)
        return entitlements.find_on(conn, user_id, order.tier, order.seats)
    return db.write_now(job)


def _counts(db) -> tuple[int, int]:
    def job(conn):
        return (conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM entitlements").fetchone()[0])
    return db.read_now(job)


# ---------------------------------------------------------------- 票是真的


def test_领到的是真票_走的是同一套到期重算(db, at):
    """免费票不是一条特批的旁路：它是一张普通的票，挂在一条 `days=3650`、
    金额 0 的订单上。**天数和到期时间都从订单流水算出来**——这正是
    这条测试要钉的：如果哪天有人给它写成「直接填一个 far-future 的到期时间」，
    退款、换号、放座那几条路就会同时看不见它。"""
    user = make_user(db)
    ent = _claim(db, user, at=at)

    assert ent.tier == "free"
    assert ent.seats == free.FREE_SEATS
    assert ent.usable(at)
    assert ent.ends_at == at + free.FREE_DAYS * clock.DAY

    order = db.read_now(lambda conn: orders.get_on(
        conn, conn.execute("SELECT order_id FROM orders WHERE entitlement_id=?",
                           (ent.entitlement_id,)).fetchone()[0]))
    assert order.amount_minor == 0
    assert order.days == free.FREE_DAYS
    assert order.tier == "free"
    assert order.status == orders.PAID
    assert order.provider == free.FREE_PROVIDER, "对账时要一眼看出这一单没有钱"
    assert order.paid_at == at


def test_领到之后坐在免费车队的号上(db, at):
    user = make_user(db)
    ent = _claim(db, user, at=at)
    where = db.read_now(lambda conn: seats.seat_on(conn, ent.entitlement_id))
    assert where is not None and where.account_id == FREE_ACCOUNT
    assert where.seat == "seat-1", "每个号的位子从 seat-1 开始数"


def test_免费的人不上付费的车(db, at):
    """两条车队互不串门。写错这一条的表现是「免费用户白得了付费号」，
    而那笔钱是我们在付。"""
    user = make_user(db)
    _claim(db, user, at=at)
    assert db.read_now(lambda conn: allocate.occupants_on(conn, PAID_ACCOUNT)) == 0
    assert db.read_now(lambda conn: allocate.occupants_on(conn, FREE_ACCOUNT)) == 1


def test_付费车队满员不影响免费席位(db, at):
    """18 项商品全都售罄（付费号一个位子都没有）时，免费车队还能进人。
    两条车队各数各的，谁满都不影响谁。

    这里数出来的**是车不是位子**：免费车不设每车上限之后，一辆活着的车
    就永远还能再收一个人，所以「还剩几个」只剩「还有几辆车」这一个答案。
    """
    def job(conn):
        # 把付费号做成「满了」：直接标下线，比塞满 5 个人更直接。
        conn.execute("UPDATE accounts SET status='paused' WHERE account_id=?",
                     (PAID_ACCOUNT,))
        return (allocate.seats_left_on(conn, "plus", 3),
                free.left_on(conn))
    paid_left, free_left = db.write_now(job)
    assert paid_left == 0
    assert free_left == 1, "一辆活着的免费车就该说「有位子」"


# ---------------------------------------------------------------- 一人一个


def test_一人只能领一个(db, at):
    user = make_user(db)
    _claim(db, user, at=at)
    before = _counts(db)
    with pytest.raises(free.AlreadyHas):
        _claim(db, user, at=at + 3600)
    assert _counts(db) == before, "拒绝的那次不该留下半截数据"


def test_手上有能用的付费票就不给领(db, at):
    """免费车队是稀缺的共享资源，而位子是有限的。手里已经有票的人再来占一个，
    挤掉的是一个本来会因此看到这个产品的人。"""
    user = make_user(db)
    _buy_paid(db, user, at)
    with pytest.raises(free.AlreadyHas):
        _claim(db, user, at=at)


def test_到期的付费票不挡免费席位(db, at):
    """「能用」才算有票。到期（包括在保留期里）的人已经没有能用的席位了，
    这时候该让他先上车——不然他会以为这个产品对他关门了。"""
    user = make_user(db)
    _buy_paid(db, user, at - 60 * clock.DAY)          # 30 天票，早过期了
    expired = db.read_now(lambda conn: entitlements.of_user_on(conn, user))
    assert expired and not expired[0].usable(at)

    ent = _claim(db, user, at=at)
    assert ent.tier == "free"


def test_免费票到期之前不用再买(db, at):
    """「不限期」是靠一个很长的天数实现的，不是靠一条特例。所以它照样会
    被重算、照样有保留期——这里只钉住它在十年内一直可用。"""
    user = make_user(db)
    ent = _claim(db, user, at=at)
    assert ent.usable(at + 9 * 365 * clock.DAY)


# ---------------------------------------------------------------- 坐满了


def test_免费车不设每车上限_十四个人之后还有位子(db, at):
    """**这条规则是用户 2026-10-16 当面定的**：「一个号挂几十个人也无所谓，
    号池多每个号负载就小一点、号池少就大一点」。

    改之前这里是「第 15 个人售罄」。那意味着 5 辆活着的免费车只有 70 个位子，
    而库里已经有 107 个免费乘客——多出来的人不是「挤」，是**根本进不来**，
    页面上只有一句「暂时满了」。现在他们进得来，代价是每人分到的额度变小，
    而那正是那句话里说的「负载就多一点」。
    """
    assert free.FREE_SEATS == 14
    for index in range(14):
        _claim(db, make_user(db, f"f{index}@example.com"), at=at)

    late = make_user(db, "fifteenth@example.com")
    ent = _claim(db, late, at=at)
    assert db.read_now(lambda conn: seats.seat_of(conn, ent.entitlement_id)) == "seat-15"
    assert db.read_now(lambda conn: allocate.occupants_on(conn, FREE_ACCOUNT)) == 15


def test_免费车队无人可坐才售罄_而且一个字节都不写(db, at):
    """先占座后开票。位子拿不到时不能留下一张没有座位的票——
    那样的票在概览上显示「可用」，点进去却进不了聊天。

    「拿不到」现在只剩一种情形：**一辆活着的免费车都没有**（车上满不满不算）。
    """
    db.write_now(lambda conn: conn.execute(
        "UPDATE accounts SET status='paused' WHERE account_id=?", (FREE_ACCOUNT,)))
    assert db.read_now(free.left_on) == 0

    leftover = make_user(db, "late@example.com")
    before = _counts(db)
    with pytest.raises(SoldOut):
        _claim(db, leftover, at=at)
    assert _counts(db) == before
    assert db.read_now(lambda conn: free.have_on(conn, leftover)) is None


def test_车队没车了也说得出你已经有了(db, at):
    """两种失败要分开：车队没车是**暂时**的，他已经有一个了是**永久**的。
    两句话不一样，用户该做的事也不一样。

    所以「他已经有一个」要先判——反过来的话，一个领过的人过几天再来点一次，
    会看到「暂时没有位子」，然后每天回来试。
    """
    user = make_user(db)
    _claim(db, user, at=at)
    db.write_now(lambda conn: conn.execute(
        "UPDATE accounts SET status='paused' WHERE account_id=?", (FREE_ACCOUNT,)))
    assert db.read_now(free.left_on) == 0

    with pytest.raises(free.AlreadyHas):
        _claim(db, user, at=at)


def test_免费车挑人最少的那一辆(db, at):
    """「均摊」不是一句口号，它就是这个比较符号。

    付费车是**反过来**的（先填满再开新号，把空号留给独享）；免费车没有独享
    这回事，用户定的就是均摊。

    局面的造法要能分辨对错：先把第二辆车**下线**，让前两个人只能落到第一辆上，
    再把第二辆放回来——这时「最少的」和「最早的」指向不同的车，于是
    「按人数挑」和「按入池时间挑」给出不同答案。第一版没这么做，
    两辆车人数一样，两条规则都指向同一辆车，那个测试证明不了任何事。
    """
    add_account(db, "free-2", tier="free", purpose="free")
    db.write_now(lambda conn: conn.execute(
        "UPDATE accounts SET status='paused' WHERE account_id='free-2'"))
    for index in range(2):
        _claim(db, make_user(db, f"a{index}@example.com"), at=at)
    assert db.read_now(lambda conn: allocate.occupants_on(conn, FREE_ACCOUNT)) == 2
    db.write_now(lambda conn: conn.execute(
        "UPDATE accounts SET status='active' WHERE account_id='free-2'"))

    ent = _claim(db, make_user(db, "spread@example.com"), at=at)
    where = db.read_now(lambda conn: seats.seat_on(conn, ent.entitlement_id))
    assert where is not None and where.account_id == "free-2", (
        "均摊该上空的那辆，而不是接着往已经坐了 2 个人的那辆上堆")


# ---------------------------------------------------------------- 免费票的边界


def test_免费票不能用来升独享(db, at):
    """免费票的「原车型价」是 0，而它的剩余时间有十年。差价公式会算出一笔
    荒唐的钱（几千块）。想升独享的人本来就该直接买一张——这里把那条路堵死，
    而不是让它算出一个数再让用户看见。"""
    user = make_user(db)
    ent = _claim(db, user, at=at)
    with pytest.raises(Denied):
        db.write_now(lambda conn: orders.create_upgrade_on(
            conn, user, ent.entitlement_id, at))


def test_免费车的车型仍然是十四_上限不是它(db, at):
    """十四还是这张票的**车型**（额度按它分），只是它不再是一道门。

    这两件事以前是同一件事，现在分开了：`FREE_SEATS` 决定每人分到几分之一，
    「还进不进得来」由有没有活着的车决定。所以这条断言留着，它守的是额度那一半。
    """
    assert free.FREE_SEATS == 14
    ent = _claim(db, make_user(db, "cap@example.com"), at=at)
    assert ent.seats == free.FREE_SEATS
    from carpool import accounts
    assert db.read_now(lambda c: accounts.quota_cap_on(c, FREE_ACCOUNT)) == free.FREE_SEATS


def test_空着的免费车按十四份分额度(db, at):
    """额度是用户看得见的东西：一辆空着的免费车先按 5 份分、等人上来再变成
    14 份的话，每个人都会看到自己的额度变一次，而那要解释一次。"""
    from carpool import accounts
    assert db.read_now(lambda c: accounts.quota_cap_on(c, FREE_ACCOUNT)) == free.FREE_SEATS
    assert db.read_now(lambda c: accounts.quota_cap_on(c, PAID_ACCOUNT)) == 5
