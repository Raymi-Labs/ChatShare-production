"""席位释放与账号清理（方案 3.3 的硬要求）。

**这是会产生真实隐私事故的地方。** ChatGPT 的「记忆」和「自定义指令」记在
**账号**上，不是记在对话上。一个独享号从用户 A 手里释放、再分给用户 B，
如果不清：B 一说话，模型就用 A 的记忆回答——A 的住址、职业、家人，直接进了
B 的对话。

所以释放流程只有一条验收标准：**清掉，并且读回确认已经读不回来**。
「发一条清除指令就算清干净了」不算——上游可能拒了、可能只清了一半、
可能这次读成功了下一次又回来了。读不回来才算通过。

清不干净的号**不许再分配**：队列里留一条 release_cleanup 待办（:func:`run`），
分配器挑号前必须先过 :func:`blocking` 这一关（方案 8.3）。

拼车号不在这里的清理范围内：拼车档记忆是关的，而且没有「一个人独占一个号」
的阶段（方案 3.3 原话）。所以只清独享（vehicle=1）释放出来的号。
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Protocol

from chatshare import clock
from chatshare.db import Db, rows
from chatshare.errors import AccountUnavailable, ChatShareError, Conflict, Cooling
from chatshare.ops import admin
from chatshare.pool import release as pool_release
from chatshare.upstream.gate import Gate, Lease, Outcome

# 释放时必须清的四项。**清单只有一份，在 `pool.release.CLEANUP_TARGETS`**——
# 两个模块各有一份清单，就会出现「一个说要清 projects、一个说要清 workspace」
# 这种局面，而漂移掉的那一项正是上一个用户的隐私。这里只提供给人看的中文名。
from chatshare.pool.release import CLEANUP_TARGETS, AccountCleaner  # noqa: E402

LABELS = {
    "memories": "记忆",
    "instructions": "自定义指令",
    "personalization": "个性化偏好（语言、主题、称呼）",
    "workspace": "个人空间内容（Projects、Gists、上传的文件）",
}

# 号的清理状态。waiting = 闸口不放行，一个字节都没发出去，稍后再来。
CLEAN = "clean"
DIRTY = "dirty"
WAITING = "waiting"

QUEUE_KIND = "release_cleanup"

# 队列项 detail 里的席位引用：一个席位只记一次，靠它做幂等。
_SEAT_REF = re.compile(r"^seat:(\d+)")
_SEAT_REF_LIKE = "seat:%"


def _seat_ref(seat_id: int) -> str:
    return f"seat:{seat_id}"


@dataclass(frozen=True)
class CleanupReport:
    account_id: str
    state: str                                       # clean / dirty / waiting
    cleared: tuple[str, ...] = ()
    failed: tuple[tuple[str, str], ...] = ()         # (目标, 没清掉的原因)
    detail: str = ""

    @property
    def clean(self) -> bool:
        return self.state == CLEAN


@dataclass(frozen=True)
class Pending:
    """队列里还没关掉的一条：这个号释放过，但还没清干净。"""

    item_id: int
    account_id: str
    seat_id: int


# ---------------------------------------------------------------- 清理


async def cleanup(db: Db, account_id: str, *, gate: Gate, cleaner: AccountCleaner,
                  at: int | None = None) -> CleanupReport:
    """清一个号，逐项读回验证。

    **清除与验证的动作在 `pool.release` 里，这里只负责排队与留痕。**
    释放是账号生命周期的事，属于号池；运维负责的是「什么时候去清、
    没清干净怎么拦住分配」。两处各写一份清理循环，就会各写一份「什么算清干净了」。
    """
    now = clock.now() if at is None else at
    try:
        result = await pool_release.release_account(db, account_id, gate=gate,
                                               cleaner=cleaner, at=now)
    except Cooling as exc:
        # 冷却中的号一个字节都不发（方案 4.5）。清不了就先不清：号继续不可分配，
        # 下一轮再来——比硬敲一个刚被限流的号去改账号设置安全得多。
        return CleanupReport(account_id, WAITING, detail=f"闸口不放行（冷却中）：{exc.reason}")
    except AccountUnavailable as exc:
        return CleanupReport(account_id, WAITING, detail=f"闸口不放行：{exc}")

    report = CleanupReport(account_id, CLEAN if result.ok else DIRTY,
                           result.cleaned, result.remaining)
    await admin.record(db, "release_cleanup", subject=account_id, ok=report.clean, at=now,
                       after={"cleared": list(report.cleared),
                              "failed": [list(item) for item in report.failed]})
    return report


# ---------------------------------------------------------------- 队列


def _new_releases_on(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """释放了独享席位、还没有人记过的号。幂等落在队列项上：一个席位只记一次。"""
    return rows(conn.execute(
        """SELECT s.account_id, s.id AS seat_id
           FROM seats s JOIN entitlements e ON e.entitlement_id = s.entitlement_id
           WHERE s.state = 'released' AND e.vehicle = 1
             AND NOT EXISTS (SELECT 1 FROM seats live WHERE live.account_id = s.account_id
                             AND live.state IN ('active','retained'))
             AND NOT EXISTS (SELECT 1 FROM ops_queue q WHERE q.kind = ?
                             AND q.subject = s.account_id
                             AND q.detail LIKE 'seat:' || s.id || ' %')
           ORDER BY s.id""",
        (QUEUE_KIND,),
    ))


async def note(db: Db, *, at: int | None = None) -> list[str]:
    """把新释放的独享号记进管理员待办（方案 8.3「独享号已释放，但还没清理干净」）。

    返回这次新记的号。幂等：重复调用不会产生第二行。
    """
    now = clock.now() if at is None else at

    def job(conn: sqlite3.Connection) -> list[str]:
        added: list[str] = []
        for row in _new_releases_on(conn):
            conn.execute(
                "INSERT INTO ops_queue(kind, subject, detail, state, created_at)"
                " VALUES (?,?,?, 'open', ?)",
                (QUEUE_KIND, row["account_id"],
                 f"{_seat_ref(row['seat_id'])} 席位释放后未清理", now),
            )
            added.append(str(row["account_id"]))
        return added

    return await db.run_write(job)


async def pending(db: Db) -> list[Pending]:
    """队列里还没清干净的号。

    只认本模块写的行（detail 以 `seat:<编号>` 开头），别人的待办不动。
    """
    def job(conn: sqlite3.Connection) -> list[Pending]:
        return [Pending(int(row["id"]), str(row["subject"]), int(m.group(1)))
                for row in rows(conn.execute(
                    "SELECT id, subject, detail FROM ops_queue"
                    " WHERE kind=? AND state='open' AND detail LIKE ? ORDER BY id",
                    (QUEUE_KIND, _SEAT_REF_LIKE)))
                if (m := _SEAT_REF.match(row["detail"])) is not None]

    return await db.run_read(job)


async def blocking(db: Db) -> list[str]:
    """还没清干净的全部号。方案 8.3 要求它们在清完之前不许重新分配。"""
    def job(conn: sqlite3.Connection) -> list[str]:
        return [str(row[0]) for row in conn.execute(
            "SELECT DISTINCT subject FROM ops_queue WHERE kind=? AND state='open'"
            " ORDER BY subject", (QUEUE_KIND,)).fetchall()]

    return await db.run_read(job)


async def _close(db: Db, item: Pending, report: CleanupReport, now: int) -> None:
    """按清理结果处理队列项：清干净就关掉，没清干净就把原因留在同一行上。

    失败时**改写的仍是同一行**（detail 里保留 `seat:<编号>` 前缀）：队列项与席位
    一一对应，重新开一行会让「这个席位清了几次」失去唯一的家。
    """
    def job(conn: sqlite3.Connection) -> None:
        if report.clean:
            conn.execute("UPDATE ops_queue SET state='done', closed_at=?"
                         " WHERE id=? AND state='open'", (now, item.item_id))
            return
        summary = "；".join(f"{LABELS[target]} {why}" for target, why in report.failed)
        conn.execute("UPDATE ops_queue SET detail=? WHERE id=? AND state='open'",
                     (f"{_seat_ref(item.seat_id)} 未清理：{summary}"[:200], item.item_id))

    await db.run_write(job)


# ---------------------------------------------------------------- 两条用法


async def run(db: Db, *, gate: Gate, cleaner: AccountCleaner, at: int | None = None) -> list[CleanupReport]:
    """后台任务的一轮：先记新释放的号，再逐个清，清干净才关掉待办。"""
    now = clock.now() if at is None else at
    await note(db, at=now)
    reports = []
    for item in await pending(db):
        # 号上又有人坐上了（换回来、或者席位被重新激活）：这一轮不动它。
        # 清理必须发生在「没人用」的时候——清一个有人正在用的号，等于把
        # 这个人的记忆当着面删掉。队列项留着，等他真走了下一轮再清。
        if await _has_live_seat_on(db, item.account_id):
            continue
        report = await cleanup(db, item.account_id, gate=gate, cleaner=cleaner, at=now)
        await _close(db, item, report, now)
        reports.append(report)
    return reports


async def release(db: Db, account_id: str, *, seat_id: int, reason: str, gate: Gate,
                  cleaner: AccountCleaner, at: int | None = None) -> CleanupReport:
    """把一个号从用户手里收回并立刻清理（管理员手工释放走这条）。

    席位必须已经释放——先释放席位再清号，顺序反了会让用户在清理期间被换号。
    定时那条路（:func:`run`）和这条走的是同一段清理代码，没有第二套。
    """
    now = clock.now() if at is None else at
    if await _has_live_seat_on(db, account_id):
        raise Conflict(f"号上还有活跃或保留中的席位，先释放席位再清理: {account_id}")
    await _ensure_noted(db, account_id, seat_id, at=now)
    item = next((p for p in await pending(db)
                 if p.account_id == account_id and p.seat_id == seat_id), None)
    if item is None:
        # 上面刚确保写过，这里就应该有；没有说明两条查询的口径对不上，
        # 属于程序错误，如实暴露而不是继续往下走。
        raise ChatShareError(f"队列项没写进去: {_seat_ref(seat_id)} ({reason})")
    report = await cleanup(db, account_id, gate=gate, cleaner=cleaner, at=now)
    await _close(db, item, report, now)
    return report


async def _ensure_noted(db: Db, account_id: str, seat_id: int, *, at: int) -> None:
    """确保这个席位有一条待办。已经记过就不动它（幂等）。"""
    def job(conn: sqlite3.Connection) -> None:
        exists = conn.execute(
            "SELECT 1 FROM ops_queue WHERE kind=? AND subject=? AND detail LIKE ? LIMIT 1",
            (QUEUE_KIND, account_id, f"{_seat_ref(seat_id)} %")).fetchone()
        if exists is None:
            conn.execute("INSERT INTO ops_queue(kind, subject, detail, state, created_at)"
                         " VALUES (?,?,?, 'open', ?)",
                         (QUEUE_KIND, account_id, f"{_seat_ref(seat_id)} 席位释放后未清理", at))

    await db.run_write(job)


async def _has_live_seat_on(db: Db, account_id: str) -> bool:
    def job(conn: sqlite3.Connection) -> bool:
        return conn.execute(
            "SELECT 1 FROM seats WHERE account_id=? AND state IN ('active','retained') LIMIT 1",
            (account_id,)).fetchone() is not None

    return await db.run_read(job)
