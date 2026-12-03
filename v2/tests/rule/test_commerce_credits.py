"""体验次数账本（方案 5.5）：四种来源、先到期先扣、turn_id 不重复扣。"""
import asyncio

import pytest

from chatshare import clock, config
from chatshare.commerce import credits
from chatshare.errors import Denied

USER = "u_test00000000000001"


def run(coro):
    return asyncio.run(coro)


def make_user(db, user_id=USER):
    with db.write() as conn:
        conn.execute("INSERT INTO users(user_id, email, password_hash, created_at)"
                     " VALUES (?,?,?,?)", (user_id, f"{user_id}@example.com", "x", clock.now()))
    return user_id


def grant(db, user_id, amount, source, ref, days):
    return run(credits.grant(db, user_id=user_id, amount=amount, source=source, ref=ref,
                             now=clock.now(), expires_at=clock.now() + days * clock.DAY))


@pytest.fixture
def user(db):
    return make_user(db)


def test_新用户10次7天(db, user):
    entry = run(credits.signup_grant(db, user, now=clock.now()))
    assert entry["amount"] == 10 == config.settings.trial_credits
    assert entry["expires_at"] == clock.now() + 7 * clock.DAY
    assert run(credits.balance(db, user, now=clock.now())) == 10


def test_四种来源都进账本(db, user):
    grant(db, user, 10, credits.SIGNUP, "", 7)
    grant(db, user, 3, credits.CHECKIN, "2036-09-17", 30)
    grant(db, user, 20, credits.PROMO, "QQ-GROUP", 30)
    grant(db, user, 10, credits.REFERRAL, "u_inviter", 30)
    assert run(credits.balance(db, user, now=clock.now())) == 43
    assert [row["source"] for row in run(credits.history(db, user))] == [
        credits.SIGNUP, credits.CHECKIN, credits.PROMO, credits.REFERRAL]


def test_同一来源同一对象只发一次(db, user):
    """幂等靠 uniq_credit_grant，不靠应用层判重。"""
    grant(db, user, 3, credits.CHECKIN, "2036-09-17", 30)
    grant(db, user, 3, credits.CHECKIN, "2036-09-17", 30)
    assert run(credits.balance(db, user, now=clock.now())) == 3

    grant(db, user, 3, credits.CHECKIN, "2036-09-18", 30)     # 换一天就是新的一笔
    assert run(credits.balance(db, user, now=clock.now())) == 6


def test_过期的发放不算余额(db, user):
    grant(db, user, 10, credits.SIGNUP, "", 7)
    clock.advance(8 * clock.DAY)
    assert run(credits.balance(db, user, now=clock.now())) == 0


def test_先扣最早到期的那笔(db, user):
    early = grant(db, user, 3, credits.CHECKIN, "2036-09-17", 7)
    late = grant(db, user, 20, credits.PROMO, "QQ-GROUP", 30)
    charge = run(credits.consume(db, user_id=user, turn_id="t_1", kind="chat", now=clock.now()))
    assert charge.entry_id == early["id"] and charge.already is False
    assert charge.remaining == 22


def test_同一笔扣完再扣下一笔(db, user):
    early = grant(db, user, 1, credits.CHECKIN, "2036-09-17", 7)
    late = grant(db, user, 5, credits.PROMO, "QQ-GROUP", 30)
    assert run(credits.consume(db, user_id=user, turn_id="t_1", kind="chat",
                               now=clock.now())).entry_id == early["id"]
    assert run(credits.consume(db, user_id=user, turn_id="t_2", kind="chat",
                               now=clock.now())).entry_id == late["id"]


def test_同一次发送不重复扣(db, user):
    grant(db, user, 10, credits.SIGNUP, "", 7)
    first = run(credits.consume(db, user_id=user, turn_id="t_1", kind="chat", now=clock.now()))
    again = run(credits.consume(db, user_id=user, turn_id="t_1", kind="chat", now=clock.now()))
    assert again.already is True             # 已经扣过，不再扣
    assert again.entry_id == first.entry_id
    assert again.remaining == first.remaining
    assert run(credits.balance(db, user, now=clock.now())) == 9
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM credit_uses WHERE turn_id='t_1'"
                            ).fetchone()[0] == 1


def test_余额为零时拒绝(db, user):
    with pytest.raises(Denied, match="已用完"):
        run(credits.consume(db, user_id=user, turn_id="t_1", kind="chat", now=clock.now()))


def test_扣光之后余额为零(db, user):
    grant(db, user, 3, credits.CHECKIN, "2036-09-17", 30)
    for index in range(3):
        run(credits.consume(db, user_id=user, turn_id=f"t_{index}", kind="chat", now=clock.now()))
    assert run(credits.balance(db, user, now=clock.now())) == 0
    with pytest.raises(Denied):
        run(credits.consume(db, user_id=user, turn_id="t_9", kind="chat", now=clock.now()))


def test_消耗行跟着被扣那笔一起过期(db, user):
    """发放 7 天后到期，用它扣掉的那一次也一起消失，账才对得上。"""
    grant(db, user, 10, credits.SIGNUP, "", 7)
    run(credits.consume(db, user_id=user, turn_id="t_1", kind="chat", now=clock.now()))
    grant(db, user, 20, credits.PROMO, "QQ-GROUP", 30)

    clock.advance(8 * clock.DAY)
    assert run(credits.balance(db, user, now=clock.now())) == 20
    with db.read() as conn:
        expires = conn.execute(
            "SELECT expires_at FROM credit_entries WHERE source='use' AND ref='t_1'"
        ).fetchone()[0]
    assert expires == clock.now() - clock.DAY

    charge = run(credits.consume(db, user_id=user, turn_id="t_2", kind="research",
                                 now=clock.now()))
    assert charge.remaining == 19


def test_负数发放被拒(db, user):
    with pytest.raises(ValueError):
        grant(db, user, -1, credits.SIGNUP, "", 7)
    with pytest.raises(ValueError):
        grant(db, user, 1, credits.USE, "t_1", 7)
