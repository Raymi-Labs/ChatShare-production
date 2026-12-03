"""健康检查：主动检查与升级判定（方案 4.3 / 4.4，PRD 08 判定表）。

分工写清楚，避免同一件事算两遍：

* **闸口**（``upstream/gate.py``）负责被动路径——每一次真实请求的结果写进状态卡。
* **本模块**负责主动路径——完整检查、补探活、故障复查，以及「繁忙超时该升级为故障」
  这种闸口看不到的判定。池子答「这个号健康吗」时只读状态卡，不重算。

判定表落在 :func:`judge` 里：输入是事实（上游如实回来的东西），输出是一个结论。
事实的取得必须经闸口（出口与指纹由闸口决定），探活必须用临时对话
（``history_and_training_disabled``），否则会在账号历史里留下检查痕迹
（方案 4.4、R4 第 1 题）。

一处真实冲突记在这里：闸口对故障号一律拒绝放行（``gate.acquire`` 的硬规则），
所以「故障号每 6 小时复查一次」不可能在故障态下发出请求。这里的做法是先把号放回
「繁忙·待恢复」再探——繁忙的定义正是「不接新用户、等待恢复」，不是撒谎；
探完没通过就按原样退回故障（:meth:`HealthChecker.recheck`）。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Literal, Protocol

from chatshare import clock, config
from chatshare.db import Db
from chatshare.errors import AccountMisconfigured, AccountUnavailable, Cooling
from chatshare.pool import accounts
from chatshare.upstream.gate import Gate, Lease, Outcome

# 探活：一次最小真实生成，用临时对话，不进账号历史（方案 4.4 / R4 第 1 题）。
PROBE_TEMPORARY_CHAT = True
PROBE_MESSAGE = "ping"

# 故障原因里机器可读的前缀。理由字段是状态卡的一部分，前缀是我们自己写的约定：
# 明确被封的号复查频率是每天一次，其他故障每 6 小时一次。
BANNED_PREFIX = "封禁："
MANUAL_PREFIX = "人工下线："

# 多久没有任何证据就判「无法归类」（PRD 判定表「其他」行）。
STALE_EVIDENCE_SECONDS = 12 * 3600

# 上游全局故障：10 分钟内 30% 以上的号同类失败（PRD 判定表「全局与本站」行）。
# 分母用「这段时间里有过证据的号」，不是全池：半夜只有 2 个号在线时，1 个失败
# 就能凑出 50%，那不是全局故障。少于 3 个号的样本一律不算（同样是为了不误判）。
OUTAGE_WINDOW_SECONDS = 10 * 60
OUTAGE_SHARE = 0.30
OUTAGE_MIN_ACCOUNTS = 3

# 订阅将在多久内到期且不自动续订时判繁忙（PRD 判定表「订阅」行）。
SUBSCRIPTION_WARN_SECONDS = 7 * 86400


# ---------------------------------------------------------------- 事实与判定


@dataclass(frozen=True)
class Facts:
    """一次完整检查里上游如实回来的事实。

    读不到的项报 None（「能读到时」才判定），不要用默认值糊过去：
    拿不到证据和证据说没事是两回事。
    """

    credential_ok: bool | None            # 令牌有效 / 续期成功
    credential_rejected: bool             # 明确被拒：需要重新登录、刷新令牌作废
    identity_matches: bool | None         # 上游返回的账号与记录一致
    plan_type: str | None                 # 上游报的档位：plus / pro / free
    subscription_ends_at: int | None
    subscription_auto_renew: bool | None
    account_disabled: bool | None         # 上游明确返回停用、封禁
    conversation_ok: bool | None          # 上游接受对话初始化请求


@dataclass(frozen=True)
class Decision:
    state: Literal["normal", "busy", "fault"]
    reason: str
    cooldown: int = 0        # 冷却秒数。0 = 不冷却（已有用户照坐）
    # 这次结论是有意复查得来的，允许把故障降为繁忙。只有 recheck() 会置它。
    confirm: bool = False
    disable: bool = False    # 立即停用（身份不一致这类安全事件）
    notify: str = ""         # 记一条 ops_queue，值为 kind；空串 = 不记


def judge(facts: Facts, *, plan_type: str, now: int) -> Decision:
    """判定表（PRD 08「判定表：每种情况对应哪个状态」）。

    多个信号同时出现取最差的：故障 > 繁忙 > 正常。
    """
    if facts.identity_matches is False:
        # 安全事件：可能让用户看到别人的数据，立即停用并通知管理员。
        return Decision("fault", "身份不一致：上游返回的账号与记录不符",
                        disable=True, notify="identity")
    if facts.account_disabled:
        return Decision("fault", f"{BANNED_PREFIX}上游明确返回账号已停用或封禁",
                        notify="credential")
    if facts.credential_rejected:
        return Decision("fault", "凭据被拒：需要重新登录，刷新令牌作废", notify="credential")
    if facts.plan_type is not None and facts.plan_type != plan_type:
        return Decision("fault", f"档位不一致：记录 {plan_type}，上游 {facts.plan_type}",
                        notify="credential")

    busy: list[str] = []
    cooldown = 0
    if facts.credential_ok is False:
        busy.append("凭据续期暂时失败")
        cooldown = config.settings.cooldown_429
    if facts.conversation_ok is False:
        busy.append("对话链路不通")
        cooldown = config.settings.cooldown_429
    if (facts.subscription_ends_at is not None
            and facts.subscription_ends_at - now <= SUBSCRIPTION_WARN_SECONDS
            and facts.subscription_auto_renew is False):
        busy.append("订阅 7 天内到期且不会自动续订")
    if busy:
        return Decision("busy", "；".join(busy), cooldown=cooldown)
    return Decision("normal", "完整检查通过")


@dataclass(frozen=True)
class Outage:
    """上游全局故障。受影响的号标繁忙，但不升级、不换号。"""

    kind: str
    verdict: str
    failed: int
    observed: int


# ---------------------------------------------------------------- 注入的检查动作


class UpstreamChecks(Protocol):
    """池子说「查什么」，``upstream/client.py`` 说「怎么查」。

    两条硬要求写在签名里：

    * 出网必须用闸口放行时给的 lease（出口与指纹由闸口决定，调用方不许自己挑）；
    * 探活必须用临时对话（``temporary_chat``），否则会在账号历史里留下检查记录。

    网络层的失败要如实返回 ``Outcome("network_error")``，不要抛：探针抛出去会让
    整轮后台检查停在这一步。
    """

    async def probe(self, lease: Lease, *, temporary_chat: bool, message: str) -> Outcome:
        """发一次最小真实生成。"""

    async def full_check(self, lease: Lease) -> Facts:
        """凭据、身份、订阅、停用、对话链路的一次性核查。"""


# ---------------------------------------------------------------- 状态卡写入
#
# **状态卡是账号健康的唯一来源（方案 1.4），写它的 SQL 只有一处，在闸口。**
# 这里以前有一份逐字相同的副本，那样两份会各自漂移——而「繁忙升级为故障」
# 这种带时限的规则漂移一次很难查（升级时限只武装一次、取最差的合并语义，
# 都是容易写错的细节）。

from chatshare.upstream.gate import (  # noqa: E402
    enter_busy,
    enter_fault,
    mark_normal as enter_normal,
)

# ---------------------------------------------------------------- 后台检查


@dataclass
class TickReport:
    """一轮后台检查做了什么。每一条都对应判定表里的一个动作。"""

    promoted: list[str] = field(default_factory=list)          # 新号通过完整检查
    upgraded: list[str] = field(default_factory=list)          # 繁忙到期 → 故障
    probed: list[tuple[str, str]] = field(default_factory=list)      # (号, 探活结论)
    rechecked: list[tuple[str, str]] = field(default_factory=list)   # (号, 复查结论)
    stale: list[str] = field(default_factory=list)             # 超过 12 小时没有证据
    outage: Outage | None = None


class HealthChecker:
    def __init__(self, db: Db, gate: Gate, checks: UpstreamChecks) -> None:
        self.db = db
        self.gate = gate
        self.checks = checks

    # ---------- 一轮 ----------

    async def tick(self, at: int | None = None) -> TickReport:
        """后台任务的一轮。顺序有意义：先升级，再让新号上岗，最后补探活与复查。"""
        now = clock.now() if at is None else at
        report = TickReport()
        report.outage = await fleet_outage(self.db, now)
        report.upgraded = await self.upgrade_due(now)

        for account_id in await self.due_for_activation(now):
            decision = await self.activate(account_id, now)
            if decision.state == "normal":
                report.promoted.append(account_id)
        for account_id in await self.due_for_probe(now):
            outcome = await self.send_probe(account_id, now)
            if outcome is not None:
                report.probed.append((account_id, outcome.verdict))
        for account_id in await self.due_for_recheck(now):
            decision = await self.recheck(account_id, now)
            if decision is not None:
                report.rechecked.append((account_id, decision.state))
        for account_id in await self.due_for_stale_evidence(now):
            await self.mark_stale(account_id, now)
            report.stale.append(account_id)
        return report

    # ---------- 新号上岗：完整检查 ----------

    async def due_for_activation(self, at: int | None = None) -> list[str]:
        now = clock.now() if at is None else at
        """还没通过完整检查的号。第一次就查；没查通就按 6 小时的节奏重试。"""

        def job(conn: sqlite3.Connection) -> list[str]:
            rows = conn.execute(
                "SELECT account_id FROM accounts WHERE status=? ORDER BY created_at, account_id",
                (accounts.LIFECYCLE_PROBING,),
            ).fetchall()
            return [r[0] for r in rows if _last_event_at(conn, r[0]) < now - config.settings.cooldown_fault]

        return await self.db.run_read(job)

    async def activate(self, account_id: str, at: int | None = None) -> Decision:
        """完整检查。全部通过才把这个号放上岗（accounts 转 normal）。"""
        now = clock.now() if at is None else at
        account = await accounts.get(self.db, account_id)
        lease = await self._lease(account_id, "credential")
        if lease is None:
            return Decision("busy", "完整检查被闸口挡下（冷却或不可用）")
        try:
            facts = await self.checks.full_check(lease)
        except AccountMisconfigured as exc:
            # 和 send_probe 同一个道理：资料有问题的号在这里也必须单独判故障，
            # 不能让异常逃出去带走整轮检查。**这条是线上实测漏掉的**——
            # 探活那条路接住了，完整检查这条没有，于是同一个坏号照样毒死整批。
            await lease.release(Outcome("network_error", detail="完整检查未汇报结果"))
            await self._misconfigured(account_id, exc, now)
            return Decision("fault", f"号的资料有问题：{exc}")
        except BaseException:
            await lease.release(Outcome("network_error", detail="完整检查未汇报结果"))
            raise
        await lease.release(Outcome("ok", detail="完整检查"))

        decision = judge(facts, plan_type=account.plan_type, now=now)
        if decision.state == "normal":
            # 「对话链路」之外还要一次真实的生成：能读凭据不等于能聊天。
            outcome = await self.send_probe(account_id, now)
            if outcome is None or outcome.verdict != "ok":
                verdict = "未探活" if outcome is None else outcome.verdict
                return Decision("busy", f"完整检查通过，但最小生成没通过：{verdict}")
            await accounts.mark_checked(self.db, account_id, at=now)
            return Decision("normal", "完整检查通过")
        await self._apply(account_id, decision, now)
        return decision

    # ---------- 补探活：6 小时没有成功生成 ----------

    async def due_for_probe(self, at: int | None = None) -> list[str]:
        now = clock.now() if at is None else at
        """正常、有人在服务、但 6 小时内没有任何成功生成的号。

        成功生成包含探活本身——否则一个没人用的号会被每 6 小时探一次而永远
        「没有成功生成」，而方案 4.8 要求每辆这样的车每天最多 4 次。
        """

        def job(conn: sqlite3.Connection) -> list[str]:
            idle = config.settings.probe_idle_hours * 3600
            rows = conn.execute(
                """SELECT c.account_id FROM state_cards c
                   JOIN accounts a ON a.account_id = c.account_id
                   WHERE c.status='normal' AND a.status=?
                   ORDER BY c.account_id""",
                (accounts.LIFECYCLE_NORMAL,),
            ).fetchall()
            return [r[0] for r in rows if _last_success_at(conn, r[0]) <= now - idle]

        return await self.db.run_read(job)

    async def send_probe(self, account_id: str, at: int | None = None, *,
                         recheck: bool = False) -> Outcome | None:
        """发一次最小探活。冷却中、故障中、已停用的号一律不碰（方案 4.5）。

        返回 None 表示这次没发出去（闸口挡下）——不是失败，也不能当成成功。
        """
        now = clock.now() if at is None else at
        lease = await self._lease(account_id, "probe", recheck=recheck)
        if lease is None:
            return None
        outcome = Outcome("network_error", detail="探活未汇报结果")
        try:
            outcome = await self.checks.probe(
                lease, temporary_chat=PROBE_TEMPORARY_CHAT, message=PROBE_MESSAGE
            )
            return outcome
        except AccountMisconfigured as exc:
            # 这个号的资料不足以发一次请求（画像缺 impersonate、没有出口）。
            # **判故障**：它确实接不了客，而「接不了客」就是故障的定义；
            # 恢复条件是有人把资料补全，不是等它自己好。
            #
            # 不接住的话，一个资料有问题的号会让**整轮**健康检查抛异常停摆，
            # 其余几十个号的复查跟着一起做不了——实测就是这样。
            await self._misconfigured(account_id, exc, now)
            return None
        finally:
            await lease.release(outcome)

    async def _misconfigured(self, account_id: str, exc: BaseException,
                             now: int) -> None:
        """把「这个号的资料不足以发一次请求」落成故障。

        完整检查与探活两条路都会撞上它，判定必须是同一份——所以只有这一个地方
        写这个结论。
        """
        await self._apply(account_id, Decision(
            "fault", f"号的资料有问题：{exc}", notify="credential"), now)

    # ---------- 故障复查 ----------

    async def due_for_recheck(self, at: int | None = None) -> list[str]:
        now = clock.now() if at is None else at
        """该复查的故障号：一般 6 小时一次；明确被封的每天一次。

        人工下线的号不在内：它的恢复条件是管理员恢复，不是自动复查。
        """

        def job(conn: sqlite3.Connection) -> list[str]:
            rows = conn.execute(
                """SELECT c.account_id, c.reason FROM state_cards c
                   JOIN accounts a ON a.account_id = c.account_id
                   WHERE c.status='fault' AND a.status <> ?
                   ORDER BY c.account_id""",
                (accounts.LIFECYCLE_DISABLED,),
            ).fetchall()
            due = []
            for row in rows:
                interval = (clock.DAY if row["reason"].startswith(BANNED_PREFIX)
                            else config.settings.cooldown_fault)
                if _last_event_at(conn, row["account_id"]) <= now - interval:
                    due.append(row["account_id"])
            return due

        return await self.db.run_read(job)

    async def recheck(self, account_id: str, at: int | None = None) -> Decision | None:
        """复查一个故障号，看能不能换回用户。

        **不动状态卡，只借一次放行**（`recheck=True`）。以前的做法是先把号临时
        改成「繁忙·待恢复」好让闸口放行，探完再退回故障——那中间一旦进程死了，
        号就永远停在繁忙，而繁忙是会到点升级的，等于把一次复查变成了状态迁移。
        """
        now = clock.now() if at is None else at
        card = await accounts.health_of(self.db, account_id)
        if card.status != "fault":
            return None

        outcome = await self.send_probe(account_id, now, recheck=True)
        if outcome is None:
            # 被闸口挡下（例如刚被真实流量打进冷却）：这次复查作废。
            # 状态卡一个字都没改过，所以什么都不用恢复。
            return None

        if outcome.verdict == "ok":
            # 闸口结算时已经写成正常了，这里只是把结论报上去。
            return Decision("normal", "复查通过")

        if outcome.verdict in ("rate_limited", "challenge"):
            # 这一条必须**自己落实**。闸口是按「偶发繁忙观测」记账的，
            # 而「故障优先于繁忙」那条规则会把这次结论吃掉——号会停在故障，
            # 复查等于白做。但这次是有意复查拿到的证据，必须生效。
            decision = Decision("busy", f"复查时仍在受限：{outcome.verdict}", confirm=True)
            await self._apply(account_id, decision, now)
            return decision

        # 其余失败：闸口不改状态，所以状态卡还是原样——**连 since 都没动**，
        # 补时的起算点不会被这次复查推后。这里不需要做任何事。
        return Decision("fault", f"复查未通过：{outcome.verdict}")

    # ---------- 升级：繁忙到期 ----------

    async def upgrade_due(self, at: int | None = None) -> list[str]:
        """繁忙超时的号升级为故障，用户自动换号（PRD 升级规则）。

        上游全局故障期间不升级：官方宕机时把全池判故障，会把所有用户换一遍号。
        """
        now = clock.now() if at is None else at
        outage = await fleet_outage(self.db, now)
        if outage is not None:
            return []

        def job(conn: sqlite3.Connection) -> list[str]:
            rows = conn.execute(
                """SELECT c.account_id, c.reason, c.since, a.status AS lifecycle
                   FROM state_cards c JOIN accounts a ON a.account_id = c.account_id
                   WHERE c.status='busy' AND c.downgrade_at > 0 AND c.downgrade_at <= ?
                   ORDER BY c.account_id""",
                (now,),
            ).fetchall()
            upgraded = []
            for row in rows:
                account_id = row["account_id"]
                # since 用繁忙的起点：那是用户第一次用不了的时刻，补时从这里算。
                enter_fault(conn, account_id, now,
                            reason=f"繁忙超时升级：{row['reason']}"[:120], since=row["since"])
                if row["lifecycle"] == accounts.LIFECYCLE_PROBING:
                    # 新号一直没通过完整检查就被判故障：凭据要人来处理，记一条待办。
                    _queue(conn, "credential", account_id,
                           f"新号未通过完整检查，已升级为故障：{row['reason']}", now)
                upgraded.append(account_id)
            return upgraded

        return await self.db.run_write(job)

    # ---------- 超过 12 小时没有任何证据 ----------

    async def due_for_stale_evidence(self, at: int | None = None) -> list[str]:
        now = clock.now() if at is None else at
        """正常、但 12 小时里一条证据都没有的号：无法归类，按繁忙处理。

        这条只在检查机制本身哑了的时候才会命中：正常跑的话每 6 小时就有一次探活，
        用户流量也会留下证据。
        """

        def job(conn: sqlite3.Connection) -> list[str]:
            rows = conn.execute(
                """SELECT c.account_id FROM state_cards c
                   JOIN accounts a ON a.account_id = c.account_id
                   WHERE c.status='normal' AND a.status=?
                   ORDER BY c.account_id""",
                (accounts.LIFECYCLE_NORMAL,),
            ).fetchall()
            return [r[0] for r in rows if _last_event_at(conn, r[0]) <= now - STALE_EVIDENCE_SECONDS]

        return await self.db.run_read(job)

    async def mark_stale(self, account_id: str, at: int | None = None) -> None:
        now = clock.now() if at is None else at

        def job(conn: sqlite3.Connection) -> None:
            enter_busy(conn, account_id, now, reason="超过 12 小时没有任何证据",
                       cooldown_until=0,
                       upgrade_after=config.settings.busy_upgrade_hours * 3600)

        await self.db.run_write(job)

    # ---------- 内部 ----------

    async def _lease(self, account_id: str, kind: str, *,
                     recheck: bool = False) -> Lease | None:
        """要一个放行许可。冷却中、故障中、已停用：这次不碰，返回 None。

        这是方案 4.5 点名要改的旧行为：检查任务不许主动去敲正在冷却的号。

        `recheck=True` 只给故障复查用——故障态在定义上就是「等人看一眼」，
        不放开就永远等不到那一眼。**这是唯一的例外。**
        """
        try:
            return await self.gate.acquire(account_id, kind, recheck=recheck)
        except (Cooling, AccountUnavailable):
            return None

    async def _apply(self, account_id: str, decision: Decision, now: int) -> None:
        def job(conn: sqlite3.Connection) -> None:
            if decision.state == "normal":
                enter_normal(conn, account_id, now)
            elif decision.state == "busy":
                enter_busy(conn, account_id, now, reason=decision.reason,
                           cooldown_until=now + decision.cooldown,
                           upgrade_after=config.settings.busy_upgrade_hours * 3600,
                           confirm=decision.confirm)
            else:
                enter_fault(conn, account_id, now, reason=decision.reason)
                if decision.disable:
                    conn.execute(
                        "UPDATE accounts SET status=?, disabled_at=? WHERE account_id=?",
                        (accounts.LIFECYCLE_DISABLED, now, account_id),
                    )
            if decision.notify:
                _queue(conn, decision.notify, account_id, decision.reason, now)

        await self.db.run_write(job)

# ---------------------------------------------------------------- 全局故障


async def fleet_outage(db: Db, now: int) -> Outage | None:
    """10 分钟内 30% 以上的号出现同类失败 → 判上游全局故障（PRD 判定表）。

    官方状态页的机器接口是另一个信号源，要真实网络，归 upstream/ops（未接）。
    """

    def job(conn: sqlite3.Connection) -> Outage | None:
        window = now - OUTAGE_WINDOW_SECONDS
        observed = conn.execute(
            "SELECT COUNT(DISTINCT account_id) FROM health_events WHERE at > ?", (window,)
        ).fetchone()[0]
        if observed < OUTAGE_MIN_ACCOUNTS:
            return None
        row = conn.execute(
            """SELECT kind, verdict, COUNT(DISTINCT account_id) AS n
               FROM health_events WHERE at > ? AND verdict <> 'ok'
               GROUP BY kind, verdict ORDER BY n DESC LIMIT 1""",
            (window,),
        ).fetchone()
        if row is None or row["n"] / observed < OUTAGE_SHARE:
            return None
        return Outage(kind=row["kind"], verdict=row["verdict"], failed=row["n"], observed=observed)

    return await db.run_read(job)


# ---------------------------------------------------------------- 小工具


def _queue(conn: sqlite3.Connection, kind: str, subject: str, detail: str, now: int) -> None:
    """记一条待办给人看。

    **同一件事没办结之前只记一条。** 待办队列是人的清单，不是事件流：一个资料
    有问题的号每 6 小时复查一次、每次都以同样的理由失败，一天会在清单上刷出
    4 条一模一样的行；8 个这样的号就是 32 条。清单被重复项淹掉就不再是清单了。
    人办结（state 不再是 open）之后，同类问题会重新记一条。
    """
    existing = conn.execute(
        "SELECT 1 FROM ops_queue WHERE kind=? AND subject=? AND state='open' LIMIT 1",
        (kind, subject),
    ).fetchone()
    if existing is not None:
        return
    conn.execute(
        "INSERT INTO ops_queue(kind, subject, detail, state, created_at) VALUES (?,?,?, 'open', ?)",
        (kind, subject, detail[:200], now),
    )


def _last_event_at(conn: sqlite3.Connection, account_id: str) -> int:
    row = conn.execute(
        "SELECT MAX(at) FROM health_events WHERE account_id=?", (account_id,)
    ).fetchone()
    return -1 if row[0] is None else int(row[0])


def _last_success_at(conn: sqlite3.Connection, account_id: str) -> int:
    """最近一次成功生成。探活也算：一次成功的探活就是「这个号还能生成」的证据。"""
    row = conn.execute(
        "SELECT MAX(at) FROM health_events WHERE account_id=? AND verdict='ok'"
        " AND kind IN ('generate','probe')",
        (account_id,),
    ).fetchone()
    return -1 if row[0] is None else int(row[0])
