"""公告板：管理员写给用户看的东西。

## 三种状态，用户只看得到一种

  draft      草稿，管理员在写
  published  上台面
  withdrawn  撤下来了，但**不删行**——「上周那条公告说了什么」以后要答得出来

筛选写在 SQL 里（`state='published'`），不是让调用方记得判断。这一条有测试
钉着，因为「后台一条草稿漏到用户面前」不是排版问题，是内部沟通泄漏。

## 置顶和横幅是两件事

`pinned` 说的是公告板上的顺序，`banner` 说的是**要不要在概览页上顶一条**。
一条公告可以只置顶不弹（比如新价格表），也可以只弹不置顶（比如一次临时维护）。
做成一个开关的话，「弹过了就别再弹」这个需求就没法表达。

## 读过就永远不再弹

`announcement_reads` 按 (公告, 用户) 记一行。**没有「已读但还想要横幅」**——
重复弹出同一件事是用户最讨厌的形态，而「没看到」的代价只是他去公告板看一眼
（公告板上它一直都在，已读不会让它消失）。

一位用户第一次登录进来会同时看到多条未读横幅吗？不会，`banner_for_on` 只返回
**最新的一条**，读掉之后才轮到下一条。一次一件事。
"""

from __future__ import annotations

import sqlite3

from . import clock
from .db import one

DRAFT = "draft"
PUBLISHED = "published"
WITHDRAWN = "withdrawn"


def published_on(conn: sqlite3.Connection, limit: int = 20) -> list[sqlite3.Row]:
    """公告板上的条目：**置顶在前，然后按发布时间从新到旧**。

    没有 `published_at` 的（理论上不该有）排在最后，而不是被时间戳 0 提到最前——
    一条永远排在最前面的公告比一条排在最后面的更糟。
    """
    return conn.execute(
        """SELECT * FROM announcements WHERE state=?
           ORDER BY pinned DESC, published_at DESC LIMIT ?""",
        (PUBLISHED, limit),
    ).fetchall()


def banner_for_on(conn: sqlite3.Connection, user_id: str) -> sqlite3.Row | None:
    """概览页上该弹的那一条，没有就 None。

    条件是**已发布 + 要弹 + 我没读过**，取最新的那条。`pinned` 不参与——
    弹不弹由 `banner` 说了算（见模块文档）。
    """
    return one(
        conn,
        """SELECT a.* FROM announcements a
           WHERE a.state=? AND a.banner=1
             AND NOT EXISTS (SELECT 1 FROM announcement_reads r
                             WHERE r.announcement_id = a.announcement_id
                               AND r.user_id = ?)
           ORDER BY a.published_at DESC LIMIT 1""",
        PUBLISHED, user_id,
    )


def mark_read_on(conn: sqlite3.Connection, user_id: str, announcement_id: str,
                 at: int | None = None) -> None:
    """记下「这个人看过了」。

    **重复标记不是错误**：用户可能双击、可能开了两个标签。第二次什么都不做
    （`DO NOTHING`），而不是报错或者把时间改掉——第一次看到它才是那个时刻。
    """
    at = clock.now() if at is None else at
    conn.execute(
        """INSERT INTO announcement_reads(announcement_id, user_id, read_at)
           VALUES (?,?,?) ON CONFLICT(announcement_id, user_id) DO NOTHING""",
        (announcement_id[:64], user_id, at),
    )


def read_ids_on(conn: sqlite3.Connection, user_id: str) -> set[str]:
    """这个人读过哪些。公告板列表用它标出「还没看过的」。"""
    rows = conn.execute(
        "SELECT announcement_id FROM announcement_reads WHERE user_id=?",
        (user_id,),
    ).fetchall()
    return {str(row["announcement_id"]) for row in rows}


def write_on(conn: sqlite3.Connection, announcement_id: str, title: str, body: str,
             *, pinned: bool = False, banner: bool = False, state: str = PUBLISHED,
             at: int | None = None) -> str:
    """写一条（管理员用，里程碑 7 的后台接这一支）。

    发布时间只在**第一次**发布时写：先草稿后发布是常规路径，重新发布一条
    已经撤下来的公告不该让它跳到列表最前面——它的内容没有变新。
    """
    at = clock.now() if at is None else at
    conn.execute(
        """INSERT INTO announcements(announcement_id, title, body, state, pinned,
                                     banner, created_at, published_at)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT(announcement_id) DO UPDATE SET
               title=excluded.title, body=excluded.body, state=excluded.state,
               pinned=excluded.pinned, banner=excluded.banner,
               published_at=CASE WHEN announcements.published_at = 0 AND
                                      excluded.state = 'published'
                                 THEN excluded.published_at
                                 ELSE announcements.published_at END""",
        (announcement_id, title, body, state, 1 if pinned else 0,
         1 if banner else 0, at, at if state == PUBLISHED else 0),
    )
    return announcement_id
