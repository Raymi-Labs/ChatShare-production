"""福利：签到、活动码、邀请（方案 5.5、5.6）。

签到  14 天窗口内累计 7 次，每次 +3 次体验；按北京时间算日期，不要求连续。
活动码 一码一人一次，+20 次；按渠道统计领取与付费。
邀请  好友首次成功对话 → 被邀请人 +10 次；好友首次付费 → 邀请人得 3 天 Plus。
      同设备、同支付账号的自邀不发；同 IP 只标记，交管理员复核。

签到窗口是「第一次签到起算，14 天」。窗口结束后可以开新一轮——这是
05-commerce.md 原文的字面读法；PRD 的「首版不自动无限重开」是针对活动
礼包的，本模块按方案执行。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import sqlite3
from zoneinfo import ZoneInfo

from chatshare import clock
from chatshare.commerce import credits, entitlements, offers
from chatshare.db import Db, rows
from chatshare.errors import Conflict, NotFound

BEIJING = ZoneInfo("Asia/Shanghai")

CHECKIN_CREDITS = 3
CHECKIN_CREDIT_DAYS = 30
CHECKIN_WINDOW_DAYS = 14
CHECKIN_LIMIT = 7

PROMO_CREDITS = 20
PROMO_CREDIT_DAYS = 30

REFERRAL_CREDITS = 10
REFERRAL_CREDIT_DAYS = 30
REFERRAL_REWARD_DAYS = 3
# 邀请奖励送的是「3 天 Plus」，方案没写车型。取独享：赠品不该被拼车空位卡住，
# 否则奖励会因为售罄而静默发不出去。要改成拼车只改这一行。
REFERRAL_REWARD_VEHICLE = offers.SOLO

SIGNAL_KINDS = ("device", "payment_account", "ip")
BLOCKING_SIGNALS = ("device", "payment_account")


def beijing_day(at: int) -> str:
    """北京时间日期。跨零点算新的一天，和用户手机上看到的日期一致。"""
    return datetime.fromtimestamp(at, BEIJING).strftime("%Y-%m-%d")


# ---------- 签到 ----------

@dataclass(frozen=True)
class Checkin:
    day: str
    count: int           # 本轮累计（含本次）
    granted: int         # 本次到账的次数
    window_ends_at: int
    already: bool


def checkin_on(conn: sqlite3.Connection, user_id: str, *, now: int) -> Checkin:
    day = beijing_day(now)
    window = conn.execute("SELECT * FROM checkin_windows WHERE user_id=?",
                          (user_id,)).fetchone()
    if window is None or int(window["ends_at"]) <= now:
        # 新窗口从这一刻起算，14 天内累计 7 次。
        conn.execute(
            "INSERT INTO checkin_windows(user_id, started_at, ends_at, count) VALUES (?,?,?,0)"
            " ON CONFLICT(user_id) DO UPDATE SET started_at=excluded.started_at,"
            " ends_at=excluded.ends_at, count=0",
            (user_id, now, now + CHECKIN_WINDOW_DAYS * clock.DAY))
        window = conn.execute("SELECT * FROM checkin_windows WHERE user_id=?",
                              (user_id,)).fetchone()

    count = int(window["count"])
    if count >= CHECKIN_LIMIT:
        raise Conflict(f"本轮签到已完成（{count}/{CHECKIN_LIMIT}）")

    cursor = conn.execute(
        "INSERT INTO checkins(user_id, day, at) VALUES (?,?,?)"
        " ON CONFLICT(user_id, day) DO NOTHING", (user_id, day, now))
    if cursor.rowcount == 0:
        # 今天已经签过。重复点击不发第二次奖。
        return Checkin(day, count, 0, int(window["ends_at"]), True)

    credits.grant_on(conn, user_id=user_id, amount=CHECKIN_CREDITS,
                     source=credits.CHECKIN, ref=day, now=now,
                     expires_at=now + CHECKIN_CREDIT_DAYS * clock.DAY)
    conn.execute("UPDATE checkin_windows SET count=count+1 WHERE user_id=?", (user_id,))
    return Checkin(day, count + 1, CHECKIN_CREDITS, int(window["ends_at"]), False)


async def checkin(db: Db, user_id: str, *, now: int) -> Checkin:
    return await db.run_write(lambda conn: checkin_on(conn, user_id, now=now))


async def checkin_state(db: Db, user_id: str, *, now: int) -> Checkin:
    """现在的签到进度（不产生任何写入）。"""
    def job(conn: sqlite3.Connection) -> Checkin:
        window = conn.execute("SELECT * FROM checkin_windows WHERE user_id=?",
                              (user_id,)).fetchone()
        if window is None or int(window["ends_at"]) <= now:
            return Checkin(beijing_day(now), 0, 0, 0, False)
        done = conn.execute("SELECT 1 FROM checkins WHERE user_id=? AND day=?",
                            (user_id, beijing_day(now))).fetchone() is not None
        return Checkin(beijing_day(now), int(window["count"]), 0, int(window["ends_at"]), done)

    return await db.run_read(job)


# ---------- 活动码 ----------

@dataclass(frozen=True)
class Redemption:
    code: str
    channel: str
    granted: int
    already: bool


async def create_code(db: Db, code: str, *, channel: str, credit_amount: int = PROMO_CREDITS,
                      valid_days: int = PROMO_CREDIT_DAYS, now: int) -> None:
    await db.run_write(lambda conn: conn.execute(
        """INSERT INTO promo_codes(code, channel, credit_amount, valid_days, active, created_at)
           VALUES (?,?,?,?,1,?)
           ON CONFLICT(code) DO UPDATE SET channel=excluded.channel,
             credit_amount=excluded.credit_amount, valid_days=excluded.valid_days""",
        (code, channel, credit_amount, valid_days, now)))


def redeem_on(conn: sqlite3.Connection, user_id: str, code: str, *, now: int) -> Redemption:
    row = conn.execute("SELECT * FROM promo_codes WHERE code=?", (code,)).fetchone()
    if row is None or not int(row["active"]):
        raise NotFound(f"活动码无效或已停用: {code}")

    cursor = conn.execute(
        "INSERT INTO promo_redemptions(code, user_id, at) VALUES (?,?,?)"
        " ON CONFLICT(code, user_id) DO NOTHING", (code, user_id, now))
    if cursor.rowcount == 0:
        return Redemption(code, str(row["channel"]), 0, True)   # 一码一人一次

    amount = int(row["credit_amount"])
    credits.grant_on(conn, user_id=user_id, amount=amount, source=credits.PROMO, ref=code,
                     now=now, expires_at=now + int(row["valid_days"]) * clock.DAY)
    return Redemption(code, str(row["channel"]), amount, False)


async def redeem(db: Db, user_id: str, code: str, *, now: int) -> Redemption:
    return await db.run_write(lambda conn: redeem_on(conn, user_id, code, now=now))


async def channel_stats(db: Db) -> list[sqlite3.Row]:
    """按渠道统计：领了多少人、其中多少人后来付了钱。"""
    return await db.run_read(lambda conn: rows(conn.execute(
        """SELECT c.channel,
                  COUNT(r.user_id) AS redeemed,
                  SUM(CASE WHEN EXISTS (SELECT 1 FROM orders o WHERE o.user_id = r.user_id
                                        AND o.status IN ('paid','refunding','refunded'))
                           THEN 1 ELSE 0 END) AS paid
           FROM promo_codes c JOIN promo_redemptions r ON r.code = c.code
           GROUP BY c.channel ORDER BY c.channel""")))


# ---------- 邀请 ----------

async def record_signal(db: Db, user_id: str, kind: str, value_digest: str, *, now: int) -> None:
    """记一个防作弊特征。只存摘要，不存原文（同设备 / 同支付账号 / 同 IP）。"""
    if kind not in SIGNAL_KINDS:
        raise ValueError(f"未知的防作弊信号: {kind}")
    def job(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO referral_signals(invitee_id, kind, value_digest, at) VALUES (?,?,?,?)",
            (user_id, kind, value_digest, now))

    await db.run_write(job)


def _self_dealt_on(conn: sqlite3.Connection, inviter_id: str, invitee_id: str) -> bool:
    """同设备或同支付账号 = 自邀。同 IP 不算——群里同一个出口的人很多。"""
    marks = ",".join("?" * len(BLOCKING_SIGNALS))
    row = conn.execute(
        f"""SELECT 1 FROM referral_signals a
            JOIN referral_signals b ON b.kind = a.kind AND b.value_digest = a.value_digest
            WHERE a.invitee_id=? AND b.invitee_id=? AND a.kind IN ({marks})
            LIMIT 1""",
        (inviter_id, invitee_id, *BLOCKING_SIGNALS)).fetchone()
    return row is not None


async def bind(db: Db, inviter_id: str, invitee_id: str, *, now: int) -> None:
    """建立邀请关系。一个被邀请人只归一个邀请人（UNIQUE(invitee_id) 说了算）。"""
    if inviter_id == invitee_id:
        raise Conflict("不能邀请自己")
    def job(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO referrals(inviter_id, invitee_id, state, created_at)"
            " VALUES (?,?,'pending',?) ON CONFLICT(invitee_id) DO NOTHING",
            (inviter_id, invitee_id, now))
        row = conn.execute("SELECT inviter_id FROM referrals WHERE invitee_id=?",
                           (invitee_id,)).fetchone()
        if row is None or row["inviter_id"] != inviter_id:
            raise Conflict("这个账号已经绑定过别的邀请人")

    await db.run_write(job)


async def referral_of(db: Db, invitee_id: str) -> sqlite3.Row | None:
    return await db.run_read(lambda conn: conn.execute(
        "SELECT * FROM referrals WHERE invitee_id=?", (invitee_id,)).fetchone())


def activate_on(conn: sqlite3.Connection, invitee_id: str, *, now: int) -> str | None:
    """好友第一次成功对话：被邀请人 +10 次。没有邀请人时返回 None（常态，不是错误）。"""
    referral = conn.execute("SELECT * FROM referrals WHERE invitee_id=?",
                            (invitee_id,)).fetchone()
    if referral is None:
        return None
    state = str(referral["state"])
    if state == "rejected":
        return state
    inviter_id = str(referral["inviter_id"])
    if _self_dealt_on(conn, inviter_id, invitee_id):
        conn.execute("UPDATE referrals SET state='rejected' WHERE invitee_id=?", (invitee_id,))
        return "rejected"
    # 发奖本身幂等（uniq_credit_grant 兜住），所以不必按 state 拦一次；
    # 状态只用来回答页面「这份邀请走到哪一步了」。
    credits.grant_on(conn, user_id=invitee_id, amount=REFERRAL_CREDITS,
                     source=credits.REFERRAL, ref=inviter_id, now=now,
                     expires_at=now + REFERRAL_CREDIT_DAYS * clock.DAY)
    if state == "pending":
        conn.execute("UPDATE referrals SET state='activated', activated_at=? WHERE invitee_id=?",
                     (now, invitee_id))
        return "activated"
    return state


def reward_on_payment_on(conn: sqlite3.Connection, invitee_id: str, *, now: int) -> str | None:
    """好友第一次付款成功：邀请人得 3 天 Plus。付款开通的同一个事务里调用。

    状态一步写到 rewarded，不经过 paid：发奖和标记在同一笔事务里，中间态写下来
    只会给人「可能卡住」的错觉。
    """
    referral = conn.execute("SELECT * FROM referrals WHERE invitee_id=?",
                            (invitee_id,)).fetchone()
    if referral is None:
        return None
    state = str(referral["state"])
    if state == "rejected":
        return state
    inviter_id = str(referral["inviter_id"])
    if _self_dealt_on(conn, inviter_id, invitee_id):
        conn.execute("UPDATE referrals SET state='rejected' WHERE invitee_id=?", (invitee_id,))
        return "rejected"
    if state == "rewarded":
        return state
    entitlements.grant_manual_on(
        conn, user_id=inviter_id, tier="plus", vehicle=REFERRAL_REWARD_VEHICLE,
        seconds=REFERRAL_REWARD_DAYS * clock.DAY, now=now,
        detail=f"referral:{invitee_id}")
    conn.execute(
        "UPDATE referrals SET state='rewarded', paid_at=? WHERE invitee_id=?", (now, invitee_id))
    return "rewarded"


async def activate(db: Db, invitee_id: str, *, now: int) -> str | None:
    return await db.run_write(lambda conn: activate_on(conn, invitee_id, now=now))
