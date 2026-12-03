"""心跳：给「后台那些定时做的事」留一个可以被看见的时间戳。

## 为什么需要它

判据 F 要求状态页能反映**对账任务**的真实状态。在有心跳之前，那个状态**没有
诚实的来源**：

  * 「进程还在吗」答的不是这个问题——一个卡在某个 `await` 上的扫，和一个正在
    正常跑的扫，在进程层面长得一模一样；
  * 「最近有没有关掉过期单」也不行——没有过期单要关的时候，两种状态给出的
    证据都是「没有」，而那不是「没在跑」。

所以扫**每跑完一轮就无条件写一次心跳**。注意「无条件」：只在实际做了事的时候
才写的话，一个安静的站点看起来就是死的。

## 读的一侧怎么看

`age_on` 是唯一有意义的读法。扫是 60 秒一轮（`app.SWEEP_SECONDS`），所以
心跳比 `STALE_AFTER` 旧就意味着**扫卡住了**——这是这一整块存在的价值。
"""
from __future__ import annotations

import sqlite3

# 心跳的名字。两个：
#   * `SWEEP` —— 每日扫（关单 / 到期 / 放座 / 票据与日志清理）；
#   * `HEALTH` —— 号池体检那一轮。
# 它们分开是因为「哪一个停了」决定去看哪一页，而合成一个有活动就跳的心跳
# 会把「体检停了」藏在一个还在动的扫后面。
SWEEP = "sweep"
HEALTH = "health"

# 多久没跳就算「卡住了」。扫是 60 秒一轮，给三倍余量：一次慢事务、一次
# 机器卡顿都还在里面，而真的停下不跑会在一分钟内被发现。
STALE_AFTER = 180


def beat_on(conn: sqlite3.Connection, at: int, note: str = "",
            name: str = SWEEP) -> None:
    """记一次心跳。**每跑完一轮都要调**，哪怕这一轮什么都没做。"""
    conn.execute(
        """INSERT INTO heartbeat(name, at, note) VALUES (?,?,?)
           ON CONFLICT(name) DO UPDATE SET at=excluded.at, note=excluded.note""",
        (name, at, note))


def last_on(conn: sqlite3.Connection, name: str = SWEEP) -> dict | None:
    """最近一次心跳；从来没有过就是 None。"""
    row = conn.execute("SELECT at, note FROM heartbeat WHERE name=?",
                       (name,)).fetchone()
    return None if row is None else {"at": int(row[0]), "note": str(row[1] or "")}


def stale(*, at: int | None, now: int, limit: int = STALE_AFTER) -> bool:
    """这一跳是不是已经不新鲜了。**从来没跳过也算不新鲜**——那正是要报的。"""
    return at is None or now - at > limit
