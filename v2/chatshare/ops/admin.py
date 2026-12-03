"""管理后台的业务逻辑（方案 8、PRD 09）。

只有一种角色、一份凭据（2026-09-30 的决定）：**不建管理员账号表、不做多用户、
不做登录记录**。既然没有第二个人能复核，就必须有事后可查的痕迹——所以每一次
改数据都写一行 ``audit_events``，保留 30 天（实测 30 天约 2.9MB，见方案 8.2）。

首页四块的数据在这里拼：①要你处理的事（``ops_queue`` 里还没关掉的）
②车队健康（读状态卡，见 ``ops/health.py``）③近 24 小时业务数字
④事故提示（官方全局故障）。

告警推送本期不做（待办 T2）：信号产生时先写一条 ``state='pending_push'`` 的
记录，将来把这个队列接到邮件/机器人上，不需要改信号的产生逻辑（方案 8.6）。
"""
from __future__ import annotations

import hmac
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable, Protocol

from chatshare import clock, config, ids
from chatshare.commerce import compensate, orders
from chatshare.db import Db, rows
from chatshare.errors import Conflict, Denied, NotFound
from chatshare.ops import health
from chatshare.pool import accounts as pool_accounts
from chatshare.pool import swap as pool_swap
from chatshare.pool.health import MANUAL_PREFIX

# 只有一份凭据，「谁改的」只有一个答案，所以 actor 是一个常量。
ACTOR = "admin"

# 留痕保留 30 天（方案 8.2 的决定）。再长没有意义，删了也不影响业务账本。
AUDIT_RETAIN_DAYS = 30

# 首页「近 24 小时」的窗口。
DAY_WINDOW = 24 * 3600

# 登录失败限流：15 分钟内 5 次。按来源摘要记，不记明文 IP（schema.sql 的老规矩）。
LOGIN_WINDOW = 15 * clock.MINUTE
LOGIN_MAX_FAILURES = 5


# ---------------------------------------------------------------- 登录


@dataclass(frozen=True)
class Session:
    actor: str
    at: int


# 失败计数留在进程内：方案 8.2 明确不做登录记录，为限流单独存一张表等于
# 把那个决定绕过一半。重启清零的代价是攻击者在重启后重新计数，
# 而重启本身就会打断攻击——这台机器上重启是低频事件。
_failures: dict[str, list[int]] = {}


def configured() -> bool:
    """凭据配好了没有。没配好一律拒绝登录，不给默认口令。"""
    user, password_hash = _credential()
    return bool(user and password_hash)


def login(username: str, password: str, *, source: str = "", at: int | None = None) -> Session:
    """账号名 + 密码登录，只有一份。失败限流按来源算。

    凭据来自 ``config.settings.admin_user`` / ``admin_password_hash``（唯一配置来源，
    值从环境变量读）。**没配就一律拒绝**，不给默认口令。
    """
    now = clock.now() if at is None else at
    key = ids.digest(source or "unknown", salt="admin-login")[:16]
    recent = [moment for moment in _failures.get(key, []) if moment > now - LOGIN_WINDOW]
    if len(recent) >= LOGIN_MAX_FAILURES:
        raise Denied("登录失败次数过多，请稍后再试")

    user, password_hash = _credential()
    if not user or not password_hash:
        raise Denied("管理员凭据未配置：ADMIN_USER / ADMIN_PASSWORD_HASH")

    # 两边都先算完再比较，不做短路：账号名对不对不该从耗时上看出来。
    name_ok = hmac.compare_digest(_name_digest(username), _name_digest(user))
    password_ok = hmac.compare_digest(_password_digest(password, user), password_hash)
    if not (name_ok and password_ok):
        recent.append(now)
        _failures[key] = recent
        raise Denied("账号名或密码不正确")

    _failures.pop(key, None)
    return Session(ACTOR, now)


def reset_login_limits() -> None:
    """清掉失败计数。测试用；线上被锁死时也可以重启进程解决。"""
    _failures.clear()


def _name_digest(value: str) -> str:
    """账号名先摘要再比较：compare_digest 只吃 ASCII，中文账号名会直接抛。"""
    return ids.digest(value, salt="admin-user")


def _password_digest(password: str, user: str) -> str:
    """口令摘要按账号名加盐。这里只是一份共享凭据，不是用户密码那一套。"""
    return ids.digest(password, salt=f"admin-password:{user}")


def _credential() -> tuple[str, str]:
    return (config.settings.admin_user.strip(), config.settings.admin_password_hash.strip())


# ---------------------------------------------------------------- 留痕


@dataclass(frozen=True)
class AuditRow:
    at: int
    actor: str
    action: str
    subject: str
    before: str
    after: str
    ok: bool


def _text(value: object) -> str:
    """变更前后在库里是文本。字典按 key 排序，两次改动才可比对。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value[:500]
    return json.dumps(value, ensure_ascii=False, sort_keys=True)[:500]


def record_on(conn: sqlite3.Connection, action: str, *, subject: str = "", before: object = None,
              after: object = None, ok: bool = True, actor: str = ACTOR, at: int) -> None:
    """写一行留痕。调用方已在写事务里时用它（和别的改动同生共死）。"""
    conn.execute(
        "INSERT INTO audit_events(at, actor, action, subject, before, after, ok)"
        " VALUES (?,?,?,?,?,?,?)",
        (at, actor, action, subject, _text(before), _text(after), 1 if ok else 0),
    )


async def record(db: Db, action: str, *, subject: str = "", before: object = None,
                 after: object = None, ok: bool = True, actor: str = ACTOR,
                 at: int | None = None) -> None:
    """写一行留痕。谁、何时、改了什么的什么、改前改后（方案 8.2 的表）。"""
    now = clock.now() if at is None else at
    await db.run_write(lambda conn: record_on(
        conn, action, subject=subject, before=before, after=after, ok=ok, actor=actor, at=now))


async def trail(db: Db, *, limit: int = 100, action: str | None = None) -> list[AuditRow]:
    """最近的留痕。默认不带筛选：出事了第一件事是看全量。"""
    def job(conn: sqlite3.Connection) -> list[AuditRow]:
        clause, args = ("", []) if action is None else (" WHERE action=?", [action])
        return [AuditRow(int(row["at"]), str(row["actor"]), str(row["action"]), str(row["subject"]),
                         str(row["before"]), str(row["after"]), bool(row["ok"]))
                for row in rows(conn.execute(
                    f"SELECT * FROM audit_events{clause} ORDER BY id DESC LIMIT ?",
                    (*args, limit)))]

    return await db.run_read(job)


async def prune_audit(db: Db, *, at: int | None = None) -> int:
    """删掉超过 30 天的留痕（方案 8.2）。后台任务调用；返回删了几行。

    只删留痕。涉及钱的记录在 orders / payment_receipts / compensations 里，
    那是业务账本，永久保留——两件事分得很清楚（方案 8.2 的原话）。
    """
    now = clock.now() if at is None else at

    def job(conn: sqlite3.Connection) -> int:
        cursor = conn.execute("DELETE FROM audit_events WHERE at <= ?",
                              (now - AUDIT_RETAIN_DAYS * clock.DAY,))
        return int(cursor.rowcount)

    return await db.run_write(job)


# ---------------------------------------------------------------- 待办与推送队列


QUEUE_KINDS = ("credential", "identity", "no_capacity", "challenge",
               "late_payment", "release_cleanup", "push")
OPEN = "open"
DONE = "done"
DISMISSED = "dismissed"
PENDING_PUSH = "pending_push"


@dataclass(frozen=True)
class QueueItem:
    id: int
    kind: str
    subject: str
    detail: str
    state: str
    created_at: int


def enqueue_on(conn: sqlite3.Connection, kind: str, *, subject: str = "", detail: str = "",
               push: bool = False, at: int) -> int:
    """写一条待办。``push=True`` 表示这条同时是「待推送」（方案 8.6）。"""
    _require_kind(kind)
    cursor = conn.execute(
        "INSERT INTO ops_queue(kind, subject, detail, state, created_at) VALUES (?,?,?,?,?)",
        (kind, subject, detail[:200], PENDING_PUSH if push else OPEN, at),
    )
    return int(cursor.lastrowid)


async def enqueue(db: Db, kind: str, *, subject: str = "", detail: str = "",
                  push: bool = False, at: int | None = None) -> int:
    now = clock.now() if at is None else at
    return await db.run_write(lambda conn: enqueue_on(
        conn, kind, subject=subject, detail=detail, push=push, at=now))


def _queue_item(row: sqlite3.Row) -> QueueItem:
    return QueueItem(int(row["id"]), str(row["kind"]), str(row["subject"]),
                     str(row["detail"]), str(row["state"]), int(row["created_at"]))


async def open_items(db: Db, *, kind: str | None = None) -> list[QueueItem]:
    """还没处理的待办。后台首页第 ① 块就是它——后台存在的意义（方案 8.3）。"""
    def job(conn: sqlite3.Connection) -> list[QueueItem]:
        clause, args = ("", []) if kind is None else (" AND kind=?", [kind])
        return [_queue_item(row) for row in rows(conn.execute(
            f"SELECT * FROM ops_queue WHERE state=?{clause} ORDER BY created_at, id",
            (OPEN, *args)))]

    return await db.run_read(job)


async def pending_push(db: Db) -> list[QueueItem]:
    """等着推送的记录。推送没做之前，它们只是留在这里（方案 8.6 的限制）。"""
    def job(conn: sqlite3.Connection) -> list[QueueItem]:
        return [_queue_item(row) for row in rows(conn.execute(
            "SELECT * FROM ops_queue WHERE state=? ORDER BY created_at, id", (PENDING_PUSH,)))]

    return await db.run_read(job)


async def resolve(db: Db, item_id: int, *, state: str = DONE, at: int | None = None,
                  actor: str = ACTOR) -> None:
    """关掉一条待办（done / dismissed）。留下谁关的。"""
    if state not in (DONE, DISMISSED):
        raise ValueError(f"待办只能关成 done 或 dismissed: {state}")
    now = clock.now() if at is None else at

    def job(conn: sqlite3.Connection) -> None:
        cursor = conn.execute(
            "UPDATE ops_queue SET state=?, closed_at=? WHERE id=? AND state IN (?,?)",
            (state, now, item_id, OPEN, PENDING_PUSH))
        if cursor.rowcount == 0:
            raise NotFound(f"待办不存在或已经关掉了: {item_id}")
        record_on(conn, f"queue_{state}", subject=str(item_id), actor=actor, at=now)

    await db.run_write(job)


def _require_kind(kind: str) -> None:
    if kind not in QUEUE_KINDS:
        raise ValueError(f"待办类型不在名单里: {kind}")


# ---------------------------------------------------------------- 首页


@dataclass(frozen=True)
class Business24h:
    signups: int
    first_chats: int
    payments: int
    revenue_minor: int


@dataclass(frozen=True)
class Home:
    todo: tuple[QueueItem, ...]        # ① 要你处理的事
    fleet: tuple[health.FleetRow, ...]  # ② 车队健康
    business: Business24h               # ③ 近 24 小时
    incidents: tuple[str, ...]          # ④ 事故提示


async def home(db: Db, *, at: int | None = None) -> Home:
    """后台首页四块（PRD Q78）。顺序就是页面上的顺序，第一块最重要。"""
    now = clock.now() if at is None else at

    def job(conn: sqlite3.Connection) -> Business24h:
        start = now - DAY_WINDOW
        signups = conn.execute("SELECT COUNT(*) FROM users WHERE created_at > ?",
                               (start,)).fetchone()[0]
        # 「首次成功对话」按账本里第一笔成功生成算：chat 与 research 都算，
        # 它就是「这个人第一次真的用上了」。
        first_chats = conn.execute(
            "SELECT COUNT(*) FROM (SELECT user_id, MIN(at) AS first_at FROM credit_uses"
            " GROUP BY user_id) WHERE first_at > ?", (start,)).fetchone()[0]
        paid = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount_minor), 0) FROM orders WHERE paid_at > ?",
            (start,)).fetchone()
        return Business24h(int(signups), int(first_chats), int(paid[0]), int(paid[1]))

    business = await db.run_read(job)
    found = await health.outage(db, at=now)
    line = health.outage_line(found)
    return Home(
        todo=tuple(await open_items(db)),
        fleet=tuple(await health.fleet(db)),
        business=business,
        incidents=(line,) if line else (),
    )


# ---------------------------------------------------------------- 报障查询


@dataclass(frozen=True)
class RequestRow:
    """诊断日志里的一条请求（第 7 章）。"""

    at: int
    feature: str
    outcome: str
    reason: str
    request_id: str


class RequestLog(Protocol):
    """诊断日志的查询口（第 7 章，保留 7 天）。

    **日志体系还没落地**（实施计划里的 A4 观测地基），本期传 None，
    查询结果会写明覆盖范围为空。查询必须能跨日志轮转文件——
    旧系统的坑就是只查当前文件，然后得出「没有错误」的结论。
    """

    async def recent(self, user_id: str, *, limit: int) -> list[RequestRow]:
        """这个用户最近的请求，新的在前。"""

    async def owner_of(self, request_id: str) -> str | None:
        """请求号属于谁。用户从使用记录里复制的就是这串编号。"""


@dataclass(frozen=True)
class SeatLine:
    entitlement_id: str
    account_id: str
    seat_state: str
    health: str
    reason: str
    plan_type: str


@dataclass(frozen=True)
class SwapLine:
    from_account_id: str
    to_account_id: str
    reason: str
    swapped_at: int
    swapped_back_at: int | None


@dataclass(frozen=True)
class Support:
    """一屏：他的权益、他坐哪个号、最近的请求、换号与补时记录（PRD Q80）。"""

    user_id: str
    email: str
    status: str
    entitlements: tuple[dict, ...]
    seats: tuple[SeatLine, ...]
    swaps: tuple[SwapLine, ...]
    compensations: tuple[dict, ...]
    requests: tuple[RequestRow, ...] | None
    coverage: str


async def support(db: Db, *, email: str | None = None, request_id: str | None = None,
                  log: RequestLog | None = None, at: int | None = None) -> Support:
    """按邮箱或请求号查一个人。两个都给了以邮箱为准。"""
    now = clock.now() if at is None else at
    if email:
        user_id, found_email, status = await _user_by_email(db, email)
    elif request_id:
        if log is None:
            raise NotFound("请求号只能从诊断日志里查，日志体系尚未接入")
        owner = await log.owner_of(request_id)
        if owner is None:
            raise NotFound(f"查不到这个请求号: {request_id}")
        user_id, found_email, status = await _user_by_id(db, owner)
    else:
        raise ValueError("要查谁：给邮箱或请求号")

    entitlements, seats, swaps, compensations = await db.run_read(
        lambda conn: _support_detail(conn, user_id))
    requests = None if log is None else tuple(await log.recent(user_id, limit=20))
    return Support(user_id, found_email, status, entitlements, seats, swaps, compensations,
                   requests, _coverage(log, now))


def _support_detail(conn: sqlite3.Connection, user_id: str) -> tuple[
        tuple[dict, ...], tuple[SeatLine, ...], tuple[SwapLine, ...], tuple[dict, ...]]:
    """报障查询要的四块数据。一次读事务里取齐，避免半屏是旧数据半屏是新的。"""
    entitlements = tuple(dict(row) for row in rows(conn.execute(
        "SELECT * FROM entitlements WHERE user_id=? ORDER BY ends_at DESC, entitlement_id",
        (user_id,))))
    seats = tuple(
        SeatLine(str(row["entitlement_id"]), str(row["account_id"]), str(row["state"]),
                 str(row["health"] or ""), str(row["reason"] or ""), str(row["plan_type"] or ""))
        for row in rows(conn.execute(
            """SELECT s.entitlement_id, s.account_id, s.state AS state,
                      c.status AS health, c.reason AS reason, a.plan_type AS plan_type
               FROM seats s
               LEFT JOIN state_cards c ON c.account_id = s.account_id
               LEFT JOIN accounts a ON a.account_id = s.account_id
               WHERE s.entitlement_id IN (SELECT entitlement_id FROM entitlements WHERE user_id=?)
                 AND s.state IN ('active','retained')
               ORDER BY s.id DESC""", (user_id,))))
    swaps = tuple(
        SwapLine(str(row["from_account_id"]), str(row["to_account_id"]), str(row["reason"]),
                 int(row["swapped_at"]), row["swapped_back_at"])
        for row in rows(conn.execute(
            "SELECT * FROM swap_records WHERE user_id=? ORDER BY swapped_at DESC LIMIT 20",
            (user_id,))))
    compensations = tuple(dict(row) for row in rows(conn.execute(
        """SELECT c.entitlement_id, c.seconds, c.reason, c.detail, c.at
           FROM compensations c JOIN entitlements e ON e.entitlement_id = c.entitlement_id
           WHERE e.user_id=? ORDER BY c.at DESC LIMIT 20""", (user_id,))))
    return entitlements, seats, swaps, compensations


def _coverage(log: RequestLog | None, now: int) -> str:
    """这次查询覆盖到哪一段。**必须写明**：不写清楚，用户会把「查不到」当成「没发生」。"""
    if log is None:
        return "诊断日志未接入（观测地基未落地），这一段查不到请求细节"
    return (f"{_stamp(now - 7 * clock.DAY)} ~ {_stamp(now)}（诊断日志保留 7 天）")


def _stamp(moment: int) -> str:
    return datetime.fromtimestamp(moment, timezone.utc).strftime("%m-%d %H:%M")


async def _user_by_email(db: Db, email: str) -> tuple[str, str, str]:
    def job(conn: sqlite3.Connection) -> tuple[str, str, str]:
        row = conn.execute("SELECT user_id, email, status FROM users WHERE email=?",
                           (email.strip().lower(),)).fetchone()
        if row is None:
            raise NotFound(f"查不到这个用户: {email}")
        return (str(row["user_id"]), str(row["email"]), str(row["status"]))

    return await db.run_read(job)


async def _user_by_id(db: Db, user_id: str) -> tuple[str, str, str]:
    def job(conn: sqlite3.Connection) -> tuple[str, str, str]:
        row = conn.execute("SELECT user_id, email, status FROM users WHERE user_id=?",
                           (user_id,)).fetchone()
        if row is None:
            raise NotFound(f"查不到这个用户: {user_id}")
        return (str(row["user_id"]), str(row["email"]), str(row["status"]))

    return await db.run_read(job)


# ---------------------------------------------------------------- 常用操作


@dataclass(frozen=True)
class Compensation:
    entitlement_id: str
    seconds: int
    ends_at_before: int
    ends_at_after: int
    reason: str
    detail: str


async def preview_compensation(db: Db, entitlement_id: str, seconds: int, *,
                               reason: str = "manual", detail: str = "") -> Compensation:
    """补时预览：到期时间会从哪天变到哪天。改了再确认，不先斩后奏（方案 8.5）。"""
    row = await _entitlement(db, entitlement_id)
    before = int(row["ends_at"])
    return Compensation(entitlement_id, seconds, before, before + seconds, reason, detail)


async def apply_compensation(db: Db, entitlement_id: str, seconds: int, *, reason: str = "manual",
                             detail: str = "", at: int | None = None,
                             actor: str = ACTOR) -> Compensation:
    """补时。走商业账本的补时（每次一行，永久保留），并留痕。"""
    now = clock.now() if at is None else at
    plan = await preview_compensation(db, entitlement_id, seconds, reason=reason, detail=detail)
    await compensate.compensate(db, entitlement_id, seconds, reason=reason, detail=detail,
                               actor=actor, now=now)
    await record(db, "compensate", subject=entitlement_id, actor=actor, at=now,
                 before={"ends_at": plan.ends_at_before},
                 after={"ends_at": plan.ends_at_after, "seconds": seconds, "detail": detail})
    return plan


async def swap_seat(db: Db, account_id: str, *, reason: str, at: int | None = None,
                    actor: str = ACTOR) -> list[pool_swap.Swap]:
    """手动换号 / 下线一个号：走和自动换号同一条路（方案 8.5），原因记为人工。

    原因前面加上「人工下线：」不是装饰——池子按这个前缀把补时归到 ``manual``
    （本站的问题），提示文案也跟着从「号坏了」变成「本站处理」。
    """
    now = clock.now() if at is None else at
    swapped = await pool_swap.swap_for_account(db, account_id, reason=f"{MANUAL_PREFIX}{reason}",
                                              at=now, compensate=commerce_compensate)
    for item in swapped:
        await record(db, "swap", subject=item.user_id, actor=actor, at=now,
                     before={"account_id": item.from_account_id},
                     after={"account_id": item.to_account_id, "reason": item.reason,
                            "compensated_seconds": item.compensated_seconds})
    return swapped


async def disable_account(db: Db, account_id: str, *, reason: str, at: int | None = None,
                          actor: str = ACTOR) -> None:
    """手动下线一个号。用户会被换走（池子按故障流程做），并且不再自动复查。"""
    now = clock.now() if at is None else at
    await pool_accounts.disable(db, account_id, reason, at=now)
    await record(db, "disable_account", subject=account_id, actor=actor, at=now,
                 after={"reason": reason})


# 例外退款只处理这三种（PRD Q81）。普通购买不退款（Q12）。
REFUND_REASONS = {"duplicate": "重复扣款", "mistake": "误扣", "undeliverable": "付款后无法交付"}

# 渠道退款口：给(订单号, 退款金额分)，回「渠道受理了没有」。
# 支付宝原路退回的具体调用还没有实现（payments.py 里只有收款那一半），
# 所以这里是注入点，不是猜测的接口。
RefundChannel = Callable[[str, int], Awaitable[bool]]


@dataclass(frozen=True)
class Refund:
    order_id: str
    amount_minor: int
    reason: str
    state: str          # refunded / paid（渠道拒绝，钱没退回去）


async def refund(db: Db, order_id: str, *, reason: str, channel: RefundChannel,
                 at: int | None = None, actor: str = ACTOR) -> Refund:
    """例外退款。只有重复扣款、误扣、付款后无法交付三种。

    状态流转按订单自己的规矩走（refunding → refunded / 退回 paid），
    渠道拒绝时订单回到已付款，不留一个「正在退款」的假状态。
    """
    if reason not in REFUND_REASONS:
        raise ValueError(f"退款原因不在名单里: {reason}")
    now = clock.now() if at is None else at
    order = await orders.get(db, order_id)
    if str(order["status"]) != "paid":
        raise Conflict(f"只有已付款的订单能退款，当前是 {order['status']}")

    amount = int(order["amount_minor"])
    await orders.mark_refunding(db, order_id, now=now)
    accepted = await channel(order_id, amount)
    if accepted:
        await orders.mark_refunded(db, order_id, now=now)
    else:
        await orders.mark_refund_failed(db, order_id, now=now)
    await record(db, "refund", subject=order_id, ok=bool(accepted), actor=actor, at=now,
                 before={"status": "paid"},
                 after={"status": "refunded" if accepted else "paid", "amount_minor": amount,
                        "reason": REFUND_REASONS[reason], "channel_accepted": accepted})
    return Refund(order_id, amount, reason, "refunded" if accepted else "paid")


async def refund_offline(db: Db, order_id: str, *, reason: str, detail: str = "",
                         actor: str = ACTOR, at: int | None = None) -> Refund:
    """登记一笔**线下**退款。

    **没有渠道退款接口。** 易支付那边退款只能人工操作，老项目为此甚至直接拒绝了
    自助退款入口，把运营者引到权益操作页（`gateway/admin.py` 的
    `routing_admin_order_refund`）。所以这里不假装调用了一个渠道——它做三件事：

      1. 把订单标为已退款（`orders.mark_refunded`，同一事务里按剩余订单重算权益）
      2. 留痕写明 `source=manual`，与渠道结算永远分得开
      3. 返回结果，由页面告诉运营者「钱要在易支付后台自己退」

    这样账上记的是真发生过的事：钱退没退是运营者的事，**订单状态与权益的回收
    是我们的事**，后者必须立刻生效——退了钱还留着服务，号池容量是按付费人数算的。
    """
    if reason not in REFUND_REASONS:
        raise ValueError(f"退款原因不在名单里: {reason}")
    now = clock.now() if at is None else at
    order = await orders.get(db, order_id)
    if str(order["status"]) != "paid":
        raise Conflict(f"只有已付款的订单能登记退款，当前是 {order['status']}")

    refunded = await orders.mark_refunded(db, order_id, now=now)
    await record(db, "refund", subject=order_id, ok=True, actor=actor, at=now,
                 before={"status": "paid"},
                 after={"status": "refunded", "amount_minor": refunded.amount_minor,
                        "reason": REFUND_REASONS[reason], "source": "manual",
                        "detail": detail})
    return Refund(order_id, refunded.amount_minor, reason, "refunded")


# ---------------------------------------------------------------- 两个注入点


def commerce_compensate(conn: sqlite3.Connection, entitlement_id: str, seconds: int, *,
                        reason: str, detail: str, at: int) -> int:
    """把池子的补时注入点接到商业账本上（池子的 ``CompensateFn`` 就是它）。

    有一处必须对齐：**返回值**。池子的约定是「回补了多少秒」，它把这个数写进
    ``Swap.compensated_seconds`` 给用户看（「已补偿 X 小时」）；而
    ``commerce.compensate.apply_on`` 回的是补时行的 id。直接把 apply_on 传进池子，
    用户会看到「已补偿 1 小时」——所以这里转一手，只对齐返回值。
    关键字参数名也对不上（池子 ``at`` / 账本 ``now``），一并在这里对齐。

    补时的账只有一个家：``commerce/compensate.py``——池子那边不复制一份。
    """
    compensate.apply_on(conn, entitlement_id, seconds, reason=reason, detail=detail, now=at)
    return seconds


async def _entitlement(db: Db, entitlement_id: str) -> sqlite3.Row:
    row = await db.run_read(lambda conn: conn.execute(
        "SELECT * FROM entitlements WHERE entitlement_id=?", (entitlement_id,)).fetchone())
    if row is None:
        raise NotFound(f"权益不存在: {entitlement_id}")
    return row
