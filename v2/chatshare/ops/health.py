"""健康三态的运维面（方案 4.3–4.6）。

状态的判定与写入只有一个家，本模块一行状态都不写：

* ``upstream/gate.py``  —— 被动路径：每一次真实请求的结果写进状态卡（冷却、升级时限）。
* ``pool/health.py``    —— 主动路径：完整检查、补探活、故障复查、繁忙超时升级，
  以及「10 分钟 30% 同类失败 = 官方全局故障」的判定。

这里解决另外三件事，都是「打开后台要能回答」的问题：

1. **看得懂**：三态各多少号、各影响多少乘客（后台首页第 ② 块的数据源）。
   数据直接读状态卡，不另算一遍（方案 8.3：同一件事只有一个数据源）。
2. **说得清**：一个号为什么是现在这个状态——状态卡的起算时刻、升级时限，
   加上证据流水（谁在什么时候看到了什么）。
3. **分得清责任**：这次不能用是号的问题、官方的问题，还是本站的问题。
   PRD Q70 要求提示按真实原因写，判定收在 :func:`blame` 一处，
   不允许各个页面自己猜——猜错的代价是用户被告知了假的原因。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from chatshare import clock
from chatshare.db import Db, rows
from chatshare.errors import NotFound
from chatshare.pool import accounts, egress
from chatshare.pool.health import MANUAL_PREFIX, Outage, fleet_outage

# 三态的显示顺序固定：正常、繁忙、故障。后台首页从上到下就是这个顺序，
# 故障排最后但永远是最后一块要看的。
STATES = ("normal", "busy", "fault")

# 责任归属。「这次用不了」的答案只有四个，多一个就是有人在猜。
ACCOUNT = "account"      # 号的问题
UPSTREAM = "upstream"    # 官方的问题
SITE = "site"            # 本站的问题
NONE = "none"            # 号是好的

# 给用户的第一句话（PRD Q70）。换号明细、补了多少小时由页面从
# swap_records / compensations 里补在后面，这里只管「是谁的问题」这句定性。
NOTICES = {
    ACCOUNT: "你使用的 ChatGPT 账号出现故障，已为你换到新账号，可以正常使用。",
    UPSTREAM: "ChatGPT 官方服务异常，正在等官方恢复；这不是你账号的问题。",
    SITE: "本站服务异常，账号状态没有变化；修复后会立即恢复。",
    NONE: "",
}


@dataclass(frozen=True)
class FleetRow:
    """一个状态有多少号、影响多少人。"""

    status: str
    accounts: int
    passengers: int      # 车上在座的付费乘客
    trials: int          # 车上搭车的试用乘客


@dataclass(frozen=True)
class Evidence:
    kind: str
    verdict: str
    detail: str
    at: int


@dataclass(frozen=True)
class AccountView:
    """一个号的运维视图：它是什么状态、为什么、上面坐着谁。"""

    account_id: str
    plan_type: str
    lifecycle: str
    health: str
    reason: str
    since: int                 # 进入当前状态的时刻（升级时限与补时都从它算）
    cooldown_until: int
    downgrade_at: int
    updated_at: int
    egress_id: str | None
    egress_state: str
    passengers: int
    trials: int
    evidence: tuple[Evidence, ...] = ()


# ---------------------------------------------------------------- 车队


async def fleet(db: Db) -> list[FleetRow]:
    """三态统计与影响面。已经停用的号不在车队里：它不在三态中的任何一态。"""
    def job(conn: sqlite3.Connection) -> list[FleetRow]:
        found = {row["status"]: row for row in rows(conn.execute(
            """SELECT c.status AS status, COUNT(*) AS accounts,
                      SUM((SELECT COUNT(*) FROM seats s
                           WHERE s.account_id=a.account_id AND s.state='active')) AS passengers,
                      SUM((SELECT COUNT(*) FROM trial_mounts t
                           WHERE t.account_id=a.account_id AND t.state='active')) AS trials
               FROM accounts a JOIN state_cards c ON c.account_id = a.account_id
               WHERE a.status <> ?
               GROUP BY c.status""",
            (accounts.LIFECYCLE_DISABLED,)))}
        return [FleetRow(status, int(row["accounts"]), int(row["passengers"]), int(row["trials"]))
                if (row := found.get(status)) is not None
                else FleetRow(status, 0, 0, 0)
                for status in STATES]

    return await db.run_read(job)


# ---------------------------------------------------------------- 单号


async def account_view(db: Db, account_id: str, *, limit: int = 10) -> AccountView:
    """一个号的完整运维视图 + 最近几条证据。

    报障查询里「他现在坐哪个号、这个号什么状态、为什么」直接用它回答。
    """
    def job(conn: sqlite3.Connection) -> AccountView:
        row = conn.execute(
            """SELECT a.account_id, a.plan_type, a.status AS lifecycle, a.egress_id,
                      c.status AS health, c.reason, c.since, c.cooldown_until,
                      c.downgrade_at, c.updated_at,
                      COALESCE(g.state, '') AS egress_state,
                      (SELECT COUNT(*) FROM seats s
                       WHERE s.account_id=a.account_id AND s.state='active') AS passengers,
                      (SELECT COUNT(*) FROM trial_mounts t
                       WHERE t.account_id=a.account_id AND t.state='active') AS trials
               FROM accounts a
               JOIN state_cards c ON c.account_id = a.account_id
               LEFT JOIN egress g ON g.egress_id = a.egress_id
               WHERE a.account_id = ?""",
            (account_id,),
        ).fetchone()
        if row is None:
            raise NotFound(f"账号不存在或没有状态卡: {account_id}")
        evidence = tuple(
            Evidence(str(item["kind"]), str(item["verdict"]), str(item["detail"]), int(item["at"]))
            for item in rows(conn.execute(
                "SELECT kind, verdict, detail, at FROM health_events"
                " WHERE account_id=? ORDER BY id DESC LIMIT ?", (account_id, limit))))
        return AccountView(
            account_id=str(row["account_id"]),
            plan_type=str(row["plan_type"]),
            lifecycle=str(row["lifecycle"]),
            health=str(row["health"]),
            reason=str(row["reason"]),
            since=int(row["since"]),
            cooldown_until=int(row["cooldown_until"]),
            downgrade_at=int(row["downgrade_at"]),
            updated_at=int(row["updated_at"]),
            egress_id=row["egress_id"],
            egress_state=str(row["egress_state"]),
            passengers=int(row["passengers"]),
            trials=int(row["trials"]),
            evidence=evidence,
        )

    return await db.run_read(job)


# ---------------------------------------------------------------- 全局故障


async def outage(db: Db, *, at: int | None = None) -> Outage | None:
    """上游全局故障（判定在 ``pool.health.fleet_outage``，这里只加一句人话）。

    官方的状态页是第二个信号源，要真实出网，还没接（方案 4.4）。
    """
    now = clock.now() if at is None else at
    return await fleet_outage(db, now)


def outage_line(found: Outage | None) -> str:
    """后台首页事故提示里的一行。没有全局故障就是空串。"""
    if found is None:
        return ""
    return (f"ChatGPT 官方异常：{found.failed}/{found.observed} 个号出现同类失败"
            f"（{found.kind}/{found.verdict}），期间不升级、不换号")


# ---------------------------------------------------------------- 责任与文案


def blame(view: AccountView, *, found: Outage | None = None) -> str:
    """这个号现在不能用，是谁的问题。见 :func:`who_to_blame`。"""
    return who_to_blame(lifecycle=view.lifecycle, reason=view.reason,
                        health=view.health, egress_state=view.egress_state,
                        outage=found is not None)


def who_to_blame(*, lifecycle: str, reason: str, health: str,
                 egress_state: str = "", outage: bool = False) -> str:
    """这个号现在不能用，是谁的问题（PRD Q70：提示按真实原因写）。

    判定顺序就是「我们自己先认账」的顺序：先看是不是我们把它停用了，
    再看是不是管理员动作，再看是不是代理不通，最后才轮到官方的全局故障，
    剩下的才归到号身上。

    **为什么收原始字段而不是必须传一个 `AccountView`**：界面上的概览页是一次
    查询把整页数据读出来的（方案 6.6：首屏一次读库），为每个权益再查一次
    `account_view` 就变成 N+1。措辞必须只有一处，所以口径抽在这里，
    两边的调用者用各自手上已有的字段调它。
    """
    if lifecycle == accounts.LIFECYCLE_DISABLED:
        return SITE
    if reason.startswith(MANUAL_PREFIX):
        return SITE
    if egress_state == egress.STATE_DOWN:
        # 出口不通是代理的问题，号本身没坏——按出口问题处理（PRD 判定表「出口」行）。
        return SITE
    if health == "normal":
        return NONE
    if outage:
        return UPSTREAM
    return ACCOUNT


def notice(who: str) -> str:
    """给用户的第一句话。``who`` 是 :func:`blame` 的返回值。"""
    return NOTICES[who]
