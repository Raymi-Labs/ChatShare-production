"""体验次数账本（方案 5.5）。

类比：一张储值卡，但每笔充值有自己的有效期。
余额不由任何地方直接改写，而是 credit_entries 求和算出来的：

    余额 = SUM(amount) 且 expires_at > 现在

发放是正数行；消耗是负数行（source='use'），它的 expires_at 跟被扣的
那笔一模一样——那笔到期时，用它扣掉的那次也一起消失，账才对得上。

四种来源：signup(+10/7天) / checkin(+3/30天) / promo(+20/30天) / referral(+10/30天)。

先扣最早到期的那笔：credit_uses.entry_id 指向被扣的那笔发放，
所以「这次为什么扣在这笔上」永远查得到。
"""
from __future__ import annotations

from dataclasses import dataclass
import sqlite3

from chatshare import clock
from chatshare.db import Db, rows
from chatshare.errors import Denied, NotFound

SIGNUP = "signup"
CHECKIN = "checkin"
PROMO = "promo"
REFERRAL = "referral"
MIGRATE = "migrate"
USE = "use"

SOURCES = (SIGNUP, CHECKIN, PROMO, REFERRAL, MIGRATE, USE)


@dataclass(frozen=True)
class Charge:
    entry_id: int | None   # 扣在哪笔上
    remaining: int         # 扣完之后的余额
    already: bool          # True = 这次发送之前就已经扣过，本次没有扣


def grant_on(conn: sqlite3.Connection, *, user_id: str, amount: int, source: str,
             ref: str, now: int, expires_at: int) -> sqlite3.Row:
    """发一笔。同一来源的同一对象只发一次——靠 uniq_credit_grant 兜住，不靠应用层判重。"""
    if amount <= 0:
        raise ValueError(f"发放次数必须为正: {amount}")
    if source == USE:
        raise ValueError("消耗不走发放")
    conn.execute(
        """INSERT INTO credit_entries(user_id, amount, source, expires_at, ref, at)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT(user_id, source, ref) WHERE amount > 0 DO NOTHING""",
        (user_id, amount, source, expires_at, ref, now),
    )
    return conn.execute(
        "SELECT * FROM credit_entries WHERE user_id=? AND source=? AND ref=? AND amount>0",
        (user_id, source, ref)).fetchone()


def balance_on(conn: sqlite3.Connection, user_id: str, now: int) -> int:
    return int(conn.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM credit_entries WHERE user_id=? AND expires_at>?",
        (user_id, now)).fetchone()[0])


def _chargeable_on(conn: sqlite3.Connection, user_id: str, now: int) -> sqlite3.Row | None:
    """最早到期、且还没扣完的那笔发放。扣光的那笔不再参与，往后顺延到下一笔。"""
    return conn.execute(
        """SELECT e.*, e.amount - (SELECT COUNT(*) FROM credit_uses u WHERE u.entry_id = e.id)
                  AS remaining
           FROM credit_entries e
           WHERE e.user_id=? AND e.amount>0 AND e.expires_at>?
             AND e.amount - (SELECT COUNT(*) FROM credit_uses u WHERE u.entry_id = e.id) > 0
           ORDER BY e.expires_at, e.id
           LIMIT 1""",
        (user_id, now)).fetchone()


def consume_on(conn: sqlite3.Connection, *, user_id: str, turn_id: str, kind: str,
               now: int) -> Charge:
    """一次成功的生成扣一次。

    turn_id 是唯一编号：同一次发送重复调用只会扣一次（credit_uses 的主键兜住）。
    没得扣抛 Denied——不许静默放行，那等于白送。
    """
    used = conn.execute("SELECT entry_id FROM credit_uses WHERE turn_id=?",
                        (turn_id,)).fetchone()
    if used is not None:
        entry_id = None if used["entry_id"] is None else int(used["entry_id"])
        return Charge(entry_id, balance_on(conn, user_id, now), True)

    entry = _chargeable_on(conn, user_id, now)
    if entry is None:
        raise Denied("体验次数已用完")

    conn.execute(
        "INSERT INTO credit_uses(turn_id, user_id, entry_id, kind, at) VALUES (?,?,?,?,?)",
        (turn_id, user_id, int(entry["id"]), kind, now))
    conn.execute(
        "INSERT INTO credit_entries(user_id, amount, source, expires_at, ref, at)"
        " VALUES (?,?,?,?,?,?)",
        (user_id, -1, USE, int(entry["expires_at"]), turn_id, now))
    return Charge(int(entry["id"]), balance_on(conn, user_id, now), False)


def history_on(conn: sqlite3.Connection, user_id: str) -> list[sqlite3.Row]:
    return rows(conn.execute(
        "SELECT * FROM credit_entries WHERE user_id=? ORDER BY at, id", (user_id,)))


async def grant(db: Db, *, user_id: str, amount: int, source: str, ref: str,
                now: int, expires_at: int) -> sqlite3.Row:
    return await db.run_write(lambda conn: grant_on(
        conn, user_id=user_id, amount=amount, source=source, ref=ref,
        now=now, expires_at=expires_at))


async def balance(db: Db, user_id: str, *, now: int) -> int:
    return await db.run_read(lambda conn: balance_on(conn, user_id, now))


async def consume(db: Db, *, user_id: str, turn_id: str, kind: str, now: int) -> Charge:
    return await db.run_write(lambda conn: consume_on(
        conn, user_id=user_id, turn_id=turn_id, kind=kind, now=now))


async def history(db: Db, user_id: str) -> list[sqlite3.Row]:
    return await db.run_read(lambda conn: history_on(conn, user_id))


async def signup_grant(db: Db, user_id: str, *, now: int) -> sqlite3.Row:
    """新用户验证邮箱后 +10，7 天有效（方案 5.5）。"""
    from chatshare import config
    return await grant(db, user_id=user_id, amount=config.settings.trial_credits, source=SIGNUP,
                       ref="", now=now,
                       expires_at=now + config.settings.trial_credit_days * clock.DAY)


def entry_on(conn: sqlite3.Connection, entry_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM credit_entries WHERE id=?", (entry_id,)).fetchone()
    if row is None:
        raise NotFound(f"流水不存在: {entry_id}")
    return row
