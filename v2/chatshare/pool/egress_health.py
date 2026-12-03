"""出口活性：**测出来的，不是猜出来的**（对齐 v1 的 `utils/proxy_probe.py`）。

为什么要有这一层：出口的 `state` 字段在导入之后**没有任何东西在维护**。实测 18 个
出口里 3 个已经连不上了，而 18 个全写着 `healthy`——新用户被分配到死出口上，
打开聊天页直接 403（正文是 `curl: (7) Failed to connect ... over proxy`）。
更糟的是迁移时的重排只看容量不看活性，把这 6 个号**搬到了死出口上**。

状态机（照抄 v1 `ALGORITHM_PROXY.md` §3，那条规则是它踩过坑之后定的）：

    healthy  --连续失败 >= 降级阈值-->  degraded  --继续失败到阈值-->  down
    degraded/down --探测连续成功满恢复冷却窗-->  healthy

三处口径，逐条记下来免得再吵：

1. **「连续失败」是连击语义，不是时间窗口**：一次成功即清零。而且它是**进程内状态**，
   重启不继承（重启后不假装自己知道历史上失败过几次）。
2. **降级要快、恢复要稳**：降级是连着几次探测失败就退，恢复要求**持续成功满一个
   冷却窗**——不是「成功 N 次」。探测是按固定周期采样的，「N 次」在周期变短时
   会变成几秒钟，而「持续时长」不变。窗内任何一次失败都从头计时。
3. **`degraded` 只挡住「新分配」，不赶走已经坐在上面的用户**：已经连上的会话
   换了 IP 反而更像风控要找的信号（换出口本身有代价，见 `migrate`）。真正要迁走
   是 `down`——出口彻底不通，用户在上面一枪都发不出去。

判据是「新号能不能往上放」，所以只影响 `allocate` 的开放判定（`_OPEN`），
不影响已经坐下的席位。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

from chatshare import clock, config
from chatshare.db import Db
from chatshare.pool import egress

# 连续失败到这个数就降级（不再接新号）。三次是 v1 的值：一次抖动不该摘掉一个出口。
DEGRADE_AFTER = 3
# 再继续失败到这个数就判「彻底不通」，进入该迁走的范围。
DOWN_AFTER = 6
# 「最近吃过挑战」的观察窗：这段时间内有号在这个出口上吃了人机挑战，就降级。
CHALLENGE_WINDOW = 15 * 60


@dataclass
class ProbeReport:
    probed: list[str] = field(default_factory=list)
    recovered: list[str] = field(default_factory=list)
    degraded: list[str] = field(default_factory=list)
    downed: list[str] = field(default_factory=list)
    challenged: list[str] = field(default_factory=list)


@dataclass
class _Streak:
    """一个出口的进程内连击计数。重启归零——这是有意的。"""
    failures: int = 0
    ok_since: int | None = None
    probed_at: int = 0


class EgressHealth:
    """出口活性的主动探测。`probe` 是注入的：`async (egress_url) -> bool`。"""

    def __init__(self) -> None:
        self._streaks: dict[str, _Streak] = {}

    def _streak(self, egress_id: str) -> _Streak:
        return self._streaks.setdefault(egress_id, _Streak())

    async def tick(self, db: Db, *, probe, at: int | None = None) -> ProbeReport:
        """探测到期的出口，按结果推进状态机。"""
        now = clock.now() if at is None else at
        interval = max(1, config.settings.egress_probe_seconds)
        report = ProbeReport()
        # 先按证据降级（挑战是 IP 级的，出口一起冷），再逐个探测。
        report.challenged = await degrade_challenged(db, at=now)
        due = [e for e in await egress.list_all(db)
               if now - self._streak(e.egress_id).probed_at >= interval]
        for item in due:
            ok = await probe(item.url)
            self._streak(item.egress_id).probed_at = now
            state = await self._apply(db, item, ok=ok, now=now, report=report)
            if state is not None and state != item.state:
                report.probed.append(item.egress_id)
        return report

    async def _apply(self, db: Db, item, *, ok: bool, now: int,
                     report: ProbeReport) -> str | None:
        streak = self._streak(item.egress_id)
        if ok:
            streak.failures = 0
            if item.state == egress.STATE_HEALTHY:
                streak.ok_since = None
                return None
            # 恢复要**持续成功满一个冷却窗**：窗内一次失败就从头计时。
            if streak.ok_since is None:
                streak.ok_since = now
            if now - streak.ok_since >= config.settings.egress_recover_seconds:
                await egress.set_state(db, item.egress_id, egress.STATE_HEALTHY)
                streak.ok_since = None
                report.recovered.append(item.egress_id)
                return egress.STATE_HEALTHY
            return None

        streak.ok_since = None
        streak.failures += 1
        if streak.failures >= DOWN_AFTER and item.state != egress.STATE_DOWN:
            await egress.set_state(db, item.egress_id, egress.STATE_DOWN)
            report.downed.append(item.egress_id)
            return egress.STATE_DOWN
        if streak.failures >= DEGRADE_AFTER and item.state == egress.STATE_HEALTHY:
            await egress.set_state(db, item.egress_id, egress.STATE_DEGRADED)
            report.degraded.append(item.egress_id)
            return egress.STATE_DEGRADED
        return None


async def degrade_challenged(db: Db, *, at: int | None = None) -> list[str]:
    """最近吃过人机挑战的那些出口：降级（不再接新号）。

    挑战是 **IP 级**的：同一个出口上最多挂 3 个号，一个号吃挑战说明这台机器的
    信任度掉了，另外两个号现在也在同一个火里。只冷那一个号，剩下两个会接着
    把 IP 打下去——v1 把这叫「整桶降级」，冷却基数是 1 小时。

    升级（放回健康）由探测负责：探测连续成功满恢复窗才放回去。
    """
    now = clock.now() if at is None else at

    def job(conn: sqlite3.Connection) -> list[str]:
        rows = conn.execute(
            """SELECT DISTINCT a.egress_id FROM health_events h
               JOIN accounts a ON a.account_id = h.account_id
               JOIN egress g ON g.egress_id = a.egress_id
               WHERE h.verdict = 'challenge' AND h.at > ?
                 AND a.egress_id IS NOT NULL AND g.state = ?""",
            (now - CHALLENGE_WINDOW, egress.STATE_HEALTHY),
        ).fetchall()
        ids = [str(r[0]) for r in rows]
        for egress_id in ids:
            egress.mark_degraded(conn, egress_id)
        return ids

    return await db.run_write(job)
