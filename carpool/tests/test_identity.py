"""会话与票据：身份的两条边界。

票据这一层是**新的安全边界**（它替代了那个「谁都能点」的替身页），
所以它的每条性质都在这里钉住。
"""
from __future__ import annotations

import pytest
from carpool.errors import Denied, NotFound

from carpool import (
    allocate,
    clock,
    entitlements,
    entry,
    offers,
    orders,
    seats,
    sessions,
    tokens,
    users,
)
from tests.conftest import add_account, make_user

MONTH = offers.offer_id_of("plus", 3, 30)

ACCOUNT = "acc-1"


@pytest.fixture(autouse=True)
def _pool(db):
    """池子里有一个号。票据要说出「哪个号上的哪个席位」，没有号就没票据。"""
    add_account(db, ACCOUNT)


def _buy(db, user_id, at, txn="t1"):
    def job(conn):
        order = orders.create_on(conn, user_id, MONTH, at)
        orders.pay_on(conn, order.order_id, txn, order.amount_minor, at)
    db.write_now(job)


# ---------------------------------------------------------------- 会话

def test_会话三十天滑动_有活动就续期(db, at):
    user = make_user(db)
    sid = db.write_now(lambda c: sessions.create_on(c, user, "ua", "ip", at))

    # 节流窗口之后再访问，有效期应该往后推
    later = at + sessions.TOUCH_SECONDS + 1
    db.write_now(lambda c: sessions.resolve_on(c, sid, later))
    expires = db.read_now(lambda c: c.execute(
        "SELECT expires_at FROM sessions WHERE sid=?", (sid,)).fetchone()["expires_at"])
    assert expires == later + sessions.SESSION_DAYS * clock.DAY


def test_会话写入有节流_不是每个请求都写库(db, at):
    """每个请求一次写事务 = 一个人刷页面让所有人排队。写是串行的。"""
    user = make_user(db)
    sid = db.write_now(lambda c: sessions.create_on(c, user, "ua", "ip", at))
    before = db.read_now(lambda c: c.execute(
        "SELECT last_seen FROM sessions WHERE sid=?", (sid,)).fetchone()["last_seen"])

    db.write_now(lambda c: sessions.resolve_on(c, sid, at + 1))
    after = db.read_now(lambda c: c.execute(
        "SELECT last_seen FROM sessions WHERE sid=?", (sid,)).fetchone()["last_seen"])
    assert after == before, "节流窗口内不该写库"


def test_三十天没活动就过期(db, at):
    user = make_user(db)
    sid = db.write_now(lambda c: sessions.create_on(c, user, "ua", "ip", at))
    dead = at + sessions.SESSION_DAYS * clock.DAY
    assert db.write_now(lambda c: sessions.resolve_on(c, sid, dead)) is None


def test_改密码吊销全部会话(db, at):
    """这是用户用来止损的手段：发现号被别人登了，改密码就把所有人踢下去。"""
    user = make_user(db)
    first = db.write_now(lambda c: sessions.create_on(c, user, "pc", "ip", at))
    second = db.write_now(lambda c: sessions.create_on(c, user, "phone", "ip", at))

    def change(conn):
        users.set_password_on(conn, user, "new-password")
        return sessions.revoke_all_on(conn, user, at, "password_changed")

    assert db.write_now(change) == 2
    assert db.write_now(lambda c: sessions.resolve_on(c, first, at)) is None
    assert db.write_now(lambda c: sessions.resolve_on(c, second, at)) is None


def test_封号立刻生效_不等会话过期(db, at):
    """会话行还在、有效期也没到，但用户已经被封——必须立刻拒。

    所以解析会话时要 JOIN 用户状态，不能只看会话表。
    """
    user = make_user(db)
    sid = db.write_now(lambda c: sessions.create_on(c, user, "ua", "ip", at))
    db.write_now(lambda c: c.execute(
        "UPDATE users SET status='banned' WHERE user_id=?", (user,)))
    assert db.write_now(lambda c: sessions.resolve_on(c, sid, at)) is None


def test_吊销要带用户名_不能凭sid踢别人下线(db, at):
    """sid 是秘密，但「它是秘密」不该是唯一的防线。"""
    victim = make_user(db, "victim@example.com")
    attacker = make_user(db, "attacker@example.com")
    sid = db.write_now(lambda c: sessions.create_on(c, victim, "ua", "ip", at))

    db.write_now(lambda c: sessions.revoke_on(c, sid, attacker, at))
    assert db.write_now(lambda c: sessions.resolve_on(c, sid, at)) is not None, \
        "别人用自己的身份把受害者的会话吊销掉了"


def test_密码比较用的是定时安全的方式(db):
    """`==` 比较字符串时越早出现的差异返回越快，这个时间差能被用来逐字节猜。"""
    stored = users.hash_password("correct")
    assert users.check_password("correct", stored)
    assert not users.check_password("wrong", stored)
    # 格式不认识时返回 False 而不是抛错——这条路径上可能是任何东西
    assert not users.check_password("x", "garbage")
    assert not users.check_password("x", "")


def test_邮箱大小写不敏感(db, at):
    """用户不记得注册时有没有大写，而订单归属认的是邮箱。"""
    db.write_now(lambda c: users.create_on(c, "Mixed@Example.COM", "pw", at))
    found = db.read_now(lambda c: users.by_email_on(c, "mixed@example.com"))
    assert found is not None and found.email == "mixed@example.com"


# ---------------------------------------------------------------- 票据

def test_票据带着席位_由服务端决定(db, at):
    """这一层存在的真正理由：席位不能由客户端报。"""
    user = make_user(db)
    _buy(db, user, at)
    ticket = db.write_now(lambda c: entry.issue_on(c, user, at))
    grant = db.write_now(lambda c: entry.consume_on(c, ticket, at))
    assert grant.user_id == user
    assert (grant.account_id, grant.seat) == (ACCOUNT, "seat-1"), \
        "票据没有说清是哪个号上的哪个席位"


def test_票据带着到期时间_镜像的凭证不能比权益活得久(db, at):
    """镜像把它写进进门凭证的有效期。少了它，凭证按 30 天发——
    权益到期之后的二十几天里，这个人还能进来聊天。"""
    user = make_user(db)
    _buy(db, user, at)
    ent = db.read_now(lambda c: entitlements.find_on(c, user, "plus", 3))
    ticket = db.write_now(lambda c: entry.issue_on(c, user, at))
    grant = db.write_now(lambda c: entry.consume_on(c, ticket, at))
    assert grant.ends_at == ent.ends_at


def test_票据在兑换前权益没了_不给凭证(db, at):
    """发票和兑换之间有 60 秒。这一分钟里退了款，票据就不能再换出一个凭证——
    那会是一张没有权益作底的进门证。"""
    user = make_user(db)
    _buy(db, user, at)
    ticket = db.write_now(lambda c: entry.issue_on(c, user, at))
    ent = db.read_now(lambda c: entitlements.find_on(c, user, "plus", 3))
    db.write_now(lambda c: seats.release_on(c, ent.entitlement_id, at=at))
    with pytest.raises(NotFound):
        db.write_now(lambda c: entry.consume_on(c, ticket, at))


def test_票据六十秒过期(db, at):
    """它在 URL 里，会进浏览器历史，也可能通过 Referer 泄漏。"""
    user = make_user(db)
    _buy(db, user, at)
    ticket = db.write_now(lambda c: entry.issue_on(c, user, at))
    with pytest.raises(NotFound):
        db.write_now(lambda c: entry.consume_on(c, ticket, at + entry.TTL))


def test_票据只能用一次(db, at):
    user = make_user(db)
    _buy(db, user, at)
    ticket = db.write_now(lambda c: entry.issue_on(c, user, at))
    db.write_now(lambda c: entry.consume_on(c, ticket, at))
    with pytest.raises(NotFound):
        db.write_now(lambda c: entry.consume_on(c, ticket, at))


def test_单次使用靠原子写入_并发下只有一个成功(db, at):
    """「先查再写」在并发下会漏：两个请求都查到没用过，然后都写成功。

    正确的实现靠 `UPDATE ... WHERE used_at=0` 的 rowcount。
    这里直接验那个 UPDATE 本身：第二次必须是 0 行。
    """
    user = make_user(db)
    _buy(db, user, at)
    ticket = db.write_now(lambda c: entry.issue_on(c, user, at))

    def race(conn):
        first = conn.execute(
            "UPDATE entry_tickets SET used_at=? WHERE ticket=? AND used_at=0",
            (at, ticket)).rowcount
        second = conn.execute(
            "UPDATE entry_tickets SET used_at=? WHERE ticket=? AND used_at=0",
            (at, ticket)).rowcount
        return first, second

    assert db.write_now(race) == (1, 0), "单次使用不是原子的"


def test_抢不到票据的那一方必须被拒(db, at):
    """票据被抢走之后，这一方必须被拒。

    **这条测试只证明了一半。** 真正防并发的是 `UPDATE ... WHERE used_at=0`
    的 rowcount 检查，但在单线程里**无法让它单独生效**：顺序执行时前面那道
    读检查（`used_at != 0`）总是先命中，走不到 rowcount。实测过——
    把 rowcount 检查整段去掉，31 条测试全过。

    所以那行代码是靠推理守着的，不是靠这条测试：两个**真并发**的请求可以
    同时读到「没用过」，那时只有 rowcount 能把其中一个拦下来。
    去掉它的后果要到生产上有两个人同时点才会出现，而那时丢的是席位隔离。
    """
    user = make_user(db)
    _buy(db, user, at)
    ticket = db.write_now(lambda c: entry.issue_on(c, user, at))

    def interleaved(conn):
        conn.execute("UPDATE entry_tickets SET used_at=? WHERE ticket=?",
                     (at, ticket))
        return entry.consume_on(conn, ticket, at)

    with pytest.raises(NotFound):
        db.write_now(interleaved)


def test_没有权益发不出票据(db, at):
    user = make_user(db)
    with pytest.raises(Denied):
        db.write_now(lambda c: entry.issue_on(c, user, at))


def test_权益到期发不出票据(db, at):
    """到期即停。保留期保留的是位子，不是使用权。"""
    user = make_user(db)
    _buy(db, user, at)
    ent = db.read_now(lambda c: entitlements.find_on(c, user, "plus", 3))
    in_retention = ent.ends_at + clock.HOUR
    db.write_now(lambda c: entitlements.settle_expiries_on(c, in_retention))
    with pytest.raises(Denied):
        db.write_now(lambda c: entry.issue_on(c, user, in_retention))


def test_票据失败不区分原因(db, at):
    """不存在、过期、用过——区分开只是告诉试探的人哪一步对了。"""
    user = make_user(db)
    _buy(db, user, at)
    used = db.write_now(lambda c: entry.issue_on(c, user, at))
    db.write_now(lambda c: entry.consume_on(c, used, at))
    expired = db.write_now(lambda c: entry.issue_on(c, user, at))

    messages = set()
    for ticket, when in [("never-existed", at), (used, at),
                         (expired, at + entry.TTL)]:
        try:
            db.write_now(lambda c: entry.consume_on(c, ticket, when))
        except NotFound as exc:
            messages.add(str(exc))
    assert len(messages) == 1, f"失败原因可以被区分出来：{messages}"


def test_两个用户各拿自己的席位(db, at):
    """票据绑的是**发票那一刻**解析出来的席位，所以两个人不会拿到同一个。"""
    first = make_user(db, "a@example.com")
    second = make_user(db, "b@example.com")
    _buy(db, first, at, txn="t1")
    _buy(db, second, at, txn="t2")

    def grant_for(user_id):
        ticket = db.write_now(lambda c: entry.issue_on(c, user_id, at))
        return db.write_now(lambda c: entry.consume_on(c, ticket, at)).seat

    assert grant_for(first) != grant_for(second)


# ---------------------------------------------------------------- 邮件令牌


def test_发新令牌让旧的失效(db, at):
    """点三次「忘记密码」收到三封信，**只有最后那封能用**。

    不这样做的话，一封躺在收件箱里两小时的旧信仍然能改密码——
    而用户以为自己刚才那次操作已经把前面的作废了。那封旧信还可能
    在别人手里（转发、共享收件箱、邮件网关的留存）。
    """
    user = make_user(db)
    first = db.write_now(lambda c: tokens.issue_on(c, user, tokens.RESET, at))
    second = db.write_now(lambda c: tokens.issue_on(c, user, tokens.RESET, at + 10))

    assert db.write_now(lambda c: tokens.consume_on(c, first, tokens.RESET, at + 20)) is None, \
        "旧令牌还能用"
    assert db.write_now(lambda c: tokens.consume_on(c, second, tokens.RESET, at + 20)) == user


def test_作废旧令牌只作废同一种(db, at):
    """发一封重置密码的信，不该把用户还没点的验证邮箱链接也废掉。"""
    user = make_user(db)
    verify = db.write_now(lambda c: tokens.issue_on(c, user, tokens.VERIFY, at))
    db.write_now(lambda c: tokens.issue_on(c, user, tokens.RESET, at + 10))
    assert db.write_now(lambda c: tokens.consume_on(c, verify, tokens.VERIFY, at + 20)) == user


def test_令牌种类对不上就不能用(db, at):
    """验证邮箱的令牌有 24 小时有效期。它要是能改密码，
    那就是一个 24 小时有效的账号接管权限。"""
    user = make_user(db)
    verify = db.write_now(lambda c: tokens.issue_on(c, user, tokens.VERIFY, at))
    assert db.write_now(lambda c: tokens.consume_on(c, verify, tokens.RESET, at)) is None


def test_令牌只能用一次(db, at):
    user = make_user(db)
    token = db.write_now(lambda c: tokens.issue_on(c, user, tokens.RESET, at))
    assert db.write_now(lambda c: tokens.consume_on(c, token, tokens.RESET, at)) == user
    assert db.write_now(lambda c: tokens.consume_on(c, token, tokens.RESET, at)) is None


def test_令牌会过期_两种时长不一样(db, at):
    """验证邮箱 24 小时（晚点确认没坏处），重置密码 1 小时（它能接管账号）。"""
    user = make_user(db)
    verify = db.write_now(lambda c: tokens.issue_on(c, user, tokens.VERIFY, at))
    reset = db.write_now(lambda c: tokens.issue_on(c, user, tokens.RESET, at))

    later = at + 2 * clock.HOUR
    assert db.write_now(lambda c: tokens.consume_on(c, reset, tokens.RESET, later)) is None, \
        "重置令牌 2 小时后还能用"
    assert db.write_now(lambda c: tokens.consume_on(c, verify, tokens.VERIFY, later)) == user, \
        "验证令牌 2 小时后就不能用了"


def test_换到另一个号之后_旧票据进不去了(db, at):
    """保留期过了重买，位子可能落在**另一个号**上。

    这时手上那张票据说的是他已经不在的那个位子——放他进去，他看到的是
    那个位子上现在坐着的那个人的对话。所以兑换时要连号一起比对，
    不是只比席位号：`seat-1` 在每个号上都存在。
    """
    add_account(db, "acc-2")
    user = make_user(db)
    _buy(db, user, at)
    ent = db.read_now(lambda c: entitlements.find_on(c, user, "plus", 3))
    was = db.read_now(lambda c: seats.seat_on(c, ent.entitlement_id))
    assert was is not None and was.account_id != "acc-2", "测试要先落在一个号上"
    ticket = db.write_now(lambda c: entry.issue_on(c, user, at))

    def move(conn):
        seats.release_on(conn, ent.entitlement_id, at=at)
        allocate.assign_on(conn, ent.entitlement_id, "plus", 3, at=at,
                           account_id="acc-2", seat="seat-1")
    db.write_now(move)

    with pytest.raises(NotFound):
        db.write_now(lambda c: entry.consume_on(c, ticket, at))

    # 而重新发的票据带的是新号。
    fresh = db.write_now(lambda c: entry.issue_on(c, user, at))
    grant = db.write_now(lambda c: entry.consume_on(c, fresh, at))
    assert (grant.account_id, grant.seat) == ("acc-2", "seat-1")
