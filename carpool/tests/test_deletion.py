"""注销：等待期、撤销、以及到点之后抹掉。

这一份测的不是页面（那是 `test_web` 的事），是**库里的状态变化**：
等待期几天、令牌存成什么、抹掉之后哪些东西必须变、哪些必须留着。

留着的那些和抹掉的同样重要：订单要留（对账）、`user_id` 要留（席位绑定和
审计指着它）、邮箱要能重新注册（他可能过两天又想买）。
"""
from __future__ import annotations

import pytest

from carpool import (clock, deletion, entitlements, offers, orders, seats,
                     sessions, users)
from carpool.errors import NotFound
from tests.conftest import add_account, make_user

MONTH = offers.offer_id_of("plus", 3, 30)
WEEK = offers.offer_id_of("plus", 3, 7)
ACCOUNT = "acc-1"


@pytest.fixture(autouse=True)
def _pool(db):
    add_account(db, ACCOUNT)


def _buy(db, user_id, offer_id=MONTH, at=None, txn="t1"):
    def job(conn):
        order = orders.create_on(conn, user_id, offer_id, at)
        orders.pay_on(conn, order.order_id, txn, order.amount_minor, at)
        return entitlements.find_on(conn, user_id, order.tier, order.seats)
    return db.write_now(job)


# ---------------------------------------------------------------- 等待期


def test_一天都没买过也要等七天(db, at):
    """下限 7 天。一个没付过钱的账号反而是最容易误注销的（试了就走）。"""
    user = make_user(db)
    # 一笔**没付款**的订单不算付费天数：钱没收到，凭什么给他更长的撤销期。
    db.write_now(lambda c: orders.create_on(c, user, MONTH, at))
    days = db.read_now(lambda c: deletion.paid_days_on(c, user))
    assert days == 0
    assert deletion.wait_days(days) == 7


def test_等待期按付费天数算_每七天加一天(db, at):
    """老代码的公式 `min(max(天数 // 7, 7), 15)`。"""
    assert deletion.wait_days(0) == 7
    assert deletion.wait_days(7) == 7
    assert deletion.wait_days(90) == 12
    assert deletion.wait_days(104) == 14


def test_等待期封顶十五天(db, at):
    """买得再多也不让一个人等一个月。超过上限的那一档必须落在 15 上。"""
    assert deletion.wait_days(105) == 15
    assert deletion.wait_days(3650) == 15


def test_退过款的订单不算付费天数(db, at):
    """钱还给他了，就不该因此多等几天。"""
    user = make_user(db)
    ent = _buy(db, user, at=at)
    order = db.read_now(lambda c: orders.of_user_on(c, user))[0]
    assert db.read_now(lambda c: deletion.paid_days_on(c, user)) == 30

    db.write_now(lambda c: orders.refund_on(c, order.order_id, at + clock.HOUR))
    assert db.read_now(lambda c: deletion.paid_days_on(c, user)) == 0
    assert ent  # 退款走的是重算，不删订单行


def test_下单时定下到期日_之后改订单也不变(db, at):
    """**等待期在提交那一刻就定了。**

    存 due_at 而不是每次现算，是因为两个都要能解释：用户看到的是
    「11 月 5 日注销」，那天到了就该执行。现算的话，中间退款一笔
    会把日期改掉，而他已经把那封信保存在日历上了。

    这里买的是 90 天卡：90 // 7 = 12，比下限 7 大——用 30 天卡测不出
    「按天数算」这一条（30 // 7 = 4，还是落在下限上）。
    """
    user = make_user(db)
    longer = offers.offer_id_of("plus", 3, 90)
    _buy(db, user, offer_id=longer, at=at)
    _token, due_at = db.write_now(lambda c: deletion.request_on(c, user, at))
    assert due_at == at + 12 * clock.DAY

    order = db.read_now(lambda c: orders.of_user_on(c, user))[0]
    db.write_now(lambda c: orders.refund_on(c, order.order_id, at + clock.HOUR))
    row = db.read_now(lambda c: deletion.pending_on(c, user))
    assert row["due_at"] == due_at, "退款把已经承诺的日期改掉了"


# ---------------------------------------------------------------- 令牌


def test_撤销令牌只存摘要(db, at):
    """库被拖走时，那封信仍然不能用。

    这一条要**验整列**，不是验某一行：只要有一列里出现过明文令牌，
    整个设计就不成立了。
    """
    user = make_user(db)
    token, _due = db.write_now(lambda c: deletion.request_on(c, user, at))
    rows = db.read_now(lambda c: c.execute(
        "SELECT token_hash FROM deletion_requests").fetchall())
    assert token
    assert all(token != row["token_hash"] for row in rows), "存了明文令牌"


def test_重新申请会让旧令牌失效(db, at):
    """收到两封信时，只有最后那封能用——和验证邮件同一个规则。"""
    user = make_user(db)
    old, _ = db.write_now(lambda c: deletion.request_on(c, user, at))
    new, _ = db.write_now(lambda c: deletion.request_on(c, user, at + 60))
    assert new != old
    assert db.write_now(lambda c: deletion.cancel_on(c, old, at)) is None, \
        "旧信还能撤销"
    assert db.write_now(lambda c: deletion.cancel_on(c, new, at)) == user


def test_撤销两次是幂等的(db, at):
    """信可能被点两次，也可能被邮件客户端预取一次。

    第二次不该说「链接无效」——他刚刚正是为了安全才点的。
    """
    user = make_user(db)
    token, _ = db.write_now(lambda c: deletion.request_on(c, user, at))
    assert db.write_now(lambda c: deletion.cancel_on(c, token, at)) == user
    assert db.write_now(lambda c: deletion.cancel_on(c, token, at + 60)) == user


def test_撤销之后可以再申请_并且真的会执行(db, at):
    """`cancelled_at` 清回 0 这一条容易漏。

    漏了的话，撤销过一次的人**再也注销不掉**：新的申请带着脏的
    `cancelled_at` 进来，`due_on` 永远跳过它，而界面上一切正常。
    """
    user = make_user(db)
    first, _ = db.write_now(lambda c: deletion.request_on(c, user, at))
    db.write_now(lambda c: deletion.cancel_on(c, first, at))
    _second, due = db.write_now(lambda c: deletion.request_on(c, user, at))

    assert db.read_now(lambda c: deletion.pending_on(c, user)) is not None
    count, _ = db.write_now(lambda c: deletion.due_on(c, due + 1))
    assert count == 1


def test_账户页的撤销不需要那封信(db, at):
    """登录着的人证明过自己是谁了，不用再回邮箱找链接。"""
    user = make_user(db)
    db.write_now(lambda c: deletion.request_on(c, user, at))
    assert db.write_now(lambda c: deletion.cancel_for_user_on(c, user, at))
    assert db.read_now(lambda c: deletion.pending_on(c, user)) is None


# ---------------------------------------------------------------- 到点执行


def test_没到点什么都不做(db, at):
    """这是整个功能的核心承诺：**等待期内不删。**"""
    user = make_user(db)
    _token, due = db.write_now(lambda c: deletion.request_on(c, user, at))
    count, freed = db.write_now(lambda c: deletion.due_on(c, due - 1))
    assert count == 0 and freed == []
    assert db.read_now(lambda c: users.get_on(c, user)).deleted_at == 0


def test_撤销过的申请到点也不执行(db, at):
    user = make_user(db)
    token, due = db.write_now(lambda c: deletion.request_on(c, user, at))
    db.write_now(lambda c: deletion.cancel_on(c, token, at))
    count, _ = db.write_now(lambda c: deletion.due_on(c, due + 1))
    assert count == 0
    assert db.read_now(lambda c: users.get_on(c, user)).deleted_at == 0


def test_到点之后身份被抹掉_但订单还留着(db, at):
    """抹掉的是「找得到他」和「进得来」，不是账。

    订单必须留：对账要用，而且它是那一笔钱的唯一记录。
    """
    user = make_user(db)
    _buy(db, user, at=at)
    _token, due = db.write_now(lambda c: deletion.request_on(c, user, at))
    count, _ = db.write_now(lambda c: deletion.due_on(c, due + 1))

    assert count == 1
    gone = db.read_now(lambda c: users.get_on(c, user))
    assert gone.deleted
    assert gone.email.endswith(f"@{deletion.DELETED_EMAIL_DOMAIN}")
    stored = db.read_now(lambda c: users.password_of_on(c, user))
    assert not users.check_password("pw", stored), "老密码还能用"
    assert len(db.read_now(lambda c: orders.of_user_on(c, user))) == 1


def test_抹掉之后原邮箱可以重新注册(db, at):
    """邮箱上有一个唯一索引；不把它改掉的话，这个人回来就注册不了，
    而他会看到「这个邮箱已经注册过了」——一个他刚刚亲手删掉的账号。"""
    user = make_user(db)
    _token, due = db.write_now(lambda c: deletion.request_on(c, user, at))
    db.write_now(lambda c: deletion.due_on(c, due + 1))

    again = db.write_now(
        lambda c: users.create_on(c, "a@example.com", "pw2", at))
    assert again != user


def test_抹掉之后席位放掉_而且要说清是哪个号上的(db, at):
    """返回的 `Seat` 必须带着 `account_id`。

    只返回席位号的话，镜像不知道去哪个号上清内容——下一个人买进来会看到
    上一个注销者的对话。这正是「注销」这件事最不该有的后果。
    """
    user = make_user(db)
    ent = _buy(db, user, at=at)
    _token, due = db.write_now(lambda c: deletion.request_on(c, user, at))
    count, freed = db.write_now(lambda c: deletion.due_on(c, due + 1))

    assert count == 1
    assert len(freed) == 1
    assert freed[0].account_id == ACCOUNT
    assert freed[0].seat
    assert db.read_now(lambda c: seats.seat_on(c, ent.entitlement_id)) is None
    assert db.read_now(lambda c: entitlements.get_on(
        c, ent.entitlement_id)).state == entitlements.REVOKED


def test_抹掉之后会话立刻认不出来(db, at):
    """`sessions.resolve_on` 要认 `deleted_at`。

    只吊销现有会话是不够的：吊销是吊销，而一条**注销那一刻正在写**的会话行
    会留在库里，它的 `revoked_at` 是 0。不认 `deleted_at` 的话，那条会话
    还能继续用——而账号已经删了。
    """
    user = make_user(db)
    sid = db.write_now(lambda c: sessions.create_on(c, user, "UA", "ip", at))
    _token, due = db.write_now(lambda c: deletion.request_on(c, user, at))
    db.write_now(lambda c: deletion.due_on(c, due + 1))

    # 手动把那一行「留在库里」的样子做出来：把吊销标记擦掉。
    db.write_now(lambda c: c.execute(
        "UPDATE sessions SET revoked_at=0 WHERE sid=?", (sid,)))
    assert db.read_now(lambda c: sessions.resolve_on(c, sid, at + 60)) is None


def test_抹掉之后登不进来(db, at):
    """抹掉的人不该还能登录——密码哈希已经不是任何密码的哈希了。"""
    user = make_user(db)
    _token, due = db.write_now(lambda c: deletion.request_on(c, user, at))
    db.write_now(lambda c: deletion.due_on(c, due + 1))

    # `by_email_on` 也找不到了（邮箱已经改了），这是第二道。
    assert db.read_now(lambda c: users.by_email_on(c, "a@example.com")) is None
    with pytest.raises(NotFound):
        db.read_now(lambda c: users.password_of_on(c, "nobody"))


def test_到点之后会话全被吊销(db, at):
    """注销时**每一行**会话都要标上吊销时间。

    这一条和「`resolve_on` 认 `deleted_at`」是两件事，两个都要：
    只吊销不认 `deleted_at`，注销那一刻正在写的那一行会活下来；
    只认 `deleted_at` 不吊销，会话表里留着一堆看起来还活着的记录，
    而任何不走 `resolve_on` 的读法（后台、审计、以后新写的一条路）都会看到它们。
    """
    user = make_user(db)
    db.write_now(lambda c: sessions.create_on(c, user, "UA", "ip", at))
    db.write_now(lambda c: sessions.create_on(c, user, "UA", "ip", at))
    _token, due = db.write_now(lambda c: deletion.request_on(c, user, at))
    db.write_now(lambda c: deletion.due_on(c, due + 1))

    alive = db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) AS n FROM sessions WHERE revoked_at=0").fetchone()["n"])
    assert alive == 0, "注销之后还有活着会话"
