"""归属和用量入库：镜像写回来、业务站读的那两样。

这一份测的是**写侧**的规则。它们的共同点是「看起来成功了」和「真的成功了」
在这里长得一样——`ON CONFLICT DO NOTHING` 不报错，`UPDATE ... WHERE seat=?`
不匹配也不报错。所以每条断言都去读结果，不读返回值。
"""
from __future__ import annotations

from carpool import clock
from carpool import conversations as convs
from tests.conftest import add_account
from tests.test_allocate import seat_them

ACCOUNT = "acc-1"
SEAT = "seat-1"


def _seated(db, account=ACCOUNT, seat=SEAT, vehicle=3):
    add_account(db, account)
    seat_them(db, account, vehicle=vehicle, seat=seat)


def _rows(db):
    return db.read_now(lambda c: [dict(r) for r in c.execute(
        "SELECT conv_id, user_id, account_id, seat, title, mode FROM conversations"
        " ORDER BY conv_id")])


def test_认领写下号_席位和用户(db):
    """`user_id` 不是镜像报上来的——它从 (号, 席位) 反查当前绑定得到。

    镜像不知道用户是谁（它只拿到席位），而这张表的外键要求用户真实存在。
    """
    _seated(db)
    assert db.write_now(lambda c: convs.claim_on(c, ACCOUNT, SEAT, "conv-a")) is True
    row = _rows(db)[0]
    assert (row["account_id"], row["seat"], row["conv_id"]) == (ACCOUNT, SEAT, "conv-a")
    assert row["user_id"], "没有写下用户"


def test_第一次认领赢_后来者不改归属(db):
    """一条对话是在**一次发送**里创建的，而那次发送只属于一个席位。

    第二次认领要么是重试（链路上本来就会重发），要么是别人伸手。
    两种都不该改归属——改了等于把别人的对话记到另一个名字下面。
    """
    _seated(db, seat="seat-1")
    seat_them(db, ACCOUNT, vehicle=3, seat="seat-2")
    assert db.write_now(lambda c: convs.claim_on(c, ACCOUNT, "seat-1", "conv-a")) is True
    assert db.write_now(lambda c: convs.claim_on(c, ACCOUNT, "seat-2", "conv-a")) is False
    assert _rows(db)[0]["seat"] == "seat-1"


def test_席位已经放掉了就不入库(db):
    """查不到用户时**不写**，而不是拿一个空用户写进去。

    外键在那儿，写空用户会直接失败；而一张「有归属但归属不到人」的行
    在后台看起来是错的另一个人。用户那边不受影响——本地账本还记着。
    """
    add_account(db, ACCOUNT)
    assert db.write_now(lambda c: convs.claim_on(c, ACCOUNT, "seat-9", "conv-x")) is False
    assert _rows(db) == []


def test_补标题只动这个席位的行(db):
    """标题是从**过滤过的**侧栏里读到的，所以看到的每一条都该是它的。

    但「该是」不是「是」——条件写在 SQL 里。少了 `seat=?` 那一段，
    另一个席位的对话标题会被隔壁的人写的字覆盖，而这件事没有任何一步会失败。
    """
    _seated(db, seat="seat-1")
    seat_them(db, ACCOUNT, vehicle=3, seat="seat-2")
    db.write_now(lambda c: convs.claim_on(c, ACCOUNT, "seat-1", "conv-a"))
    db.write_now(lambda c: convs.claim_on(c, ACCOUNT, "seat-2", "conv-b"))

    changed = db.write_now(lambda c: convs.titles_on(
        c, ACCOUNT, "seat-1", {"conv-a": "我的标题", "conv-b": "别人的标题"}))
    assert changed == 1, "改了不属于这个席位的行"
    titles = {r["conv_id"]: r["title"] for r in _rows(db)}
    assert titles == {"conv-a": "我的标题", "conv-b": ""}


def test_读回来的是这个号的归属_不会跨号(db):
    """启动时补归属读的就是它。少了 `account_id=?`，两个号的内容会混在一起
    ——而席位号在每个号上都存在，混起来以后谁也说不清哪条是谁的。"""
    _seated(db, account="acc-1", seat="seat-1")
    _seated(db, account="acc-2", seat="seat-1")
    db.write_now(lambda c: convs.claim_on(c, "acc-1", "seat-1", "conv-a"))
    db.write_now(lambda c: convs.claim_on(c, "acc-2", "seat-1", "conv-b"))

    assert db.read_now(lambda c: convs.owned_on(c, "acc-1")) == {"conv-a": "seat-1"}
    assert db.read_now(lambda c: convs.owned_on(c, "acc-2")) == {"conv-b": "seat-1"}


def test_不可用的对话不算拥有(db):
    """换号之后旧对话是 `unavailable`（PRD 05 Q53）。放它进「拥有」，
    镜像会在侧栏里画出它、然后下一个请求把它拒掉——一条点不开的条目。"""
    _seated(db)
    db.write_now(lambda c: convs.claim_on(c, ACCOUNT, SEAT, "conv-a"))
    db.write_now(lambda c: c.execute(
        "UPDATE conversations SET mode='unavailable' WHERE conv_id='conv-a'"))
    assert db.read_now(lambda c: convs.owned_on(c, ACCOUNT)) == {}


def test_用量是覆盖不是累加(db):
    """镜像报的是它自己那份计数器的**当前值**。

    累加会把同一个回合算两遍：镜像记了一次，这里再加一次。症状是额度
    提早用完，而两边各自的账都对。
    """
    _seated(db)
    db.write_now(lambda c: convs.record_usage_on(c, ACCOUNT, SEAT, "image_gen", 3))
    db.write_now(lambda c: convs.record_usage_on(c, ACCOUNT, SEAT, "image_gen", 5))
    got = db.read_now(lambda c: convs.usage_on(c, ACCOUNT))
    assert got[(SEAT, "image_gen", "")] == 5


def test_用量按窗口分开(db):
    """上游的重置窗口一变，计数就该从头算——所以窗口是键的一部分。"""
    _seated(db)
    db.write_now(lambda c: convs.record_usage_on(
        c, ACCOUNT, SEAT, "image_gen", 3, window_key="w1"))
    db.write_now(lambda c: convs.record_usage_on(
        c, ACCOUNT, SEAT, "image_gen", 1, window_key="w2"))
    got = db.read_now(lambda c: convs.usage_on(c, ACCOUNT))
    assert got[(SEAT, "image_gen", "w1")] == 3
    assert got[(SEAT, "image_gen", "w2")] == 1


def test_备注字段不会被当成归属(db, at):
    """`last_seen_at` 跟着标题一起推，因为「他最近还看到过它」就是同一时刻的事。"""
    _seated(db)
    db.write_now(lambda c: convs.claim_on(c, ACCOUNT, SEAT, "conv-a", at=at))
    later = at + 3600
    db.write_now(lambda c: convs.titles_on(c, ACCOUNT, SEAT, {"conv-a": "标题"}, at=later))
    row = db.read_now(lambda c: c.execute(
        "SELECT created_at, last_seen_at FROM conversations WHERE conv_id='conv-a'").fetchone())
    assert row["created_at"] == at and row["last_seen_at"] == later


def test_放座时刻是凭证作废的依据_业务站也存着(db, at):
    """本地账本丢了之后，`released` 也一起丢——而那是**凭证作废的依据**。

    只补归属不补它，等于把所有老凭证一起复活：上一位乘客的凭证签名有效、
    没过期、席位号相同，他就能读到下一位买家的会话。业务站本来就有这个时刻
    （`seat_bindings.released_at`），所以补得回来。
    """
    _seated(db)
    db.write_now(lambda c: convs.claim_on(c, ACCOUNT, SEAT, "conv-a"))
    assert db.read_now(lambda c: convs.released_on(c, ACCOUNT)) == {}

    db.write_now(lambda c: c.execute(
        "UPDATE seat_bindings SET state='released', released_at=? WHERE account_id=?",
        (at, ACCOUNT)))
    # 秒转毫秒：镜像那边的单位是毫秒，它拿它和凭证的签发时刻（毫秒）比。
    assert db.read_now(lambda c: convs.released_on(c, ACCOUNT)) == {SEAT: at * 1000}
