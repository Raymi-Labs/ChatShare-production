"""历史对话的归属台账（方案 3.5）。

**本站不保存对话正文**，只保存「编号、标题、时间、属于谁、正文在哪个号上」
（PRD 第 51、56 题）。这样做有两个后果，都是想要的：

  1. 侧栏列表**完全由本站回答，不访问上游**。上游的列表是整号所有人的，
     不能转发；而且旧系统正是被这个列表拖垮的——86% 的历史读取来自一个
     每 30 秒的后台任务，728 次 429 全撞在一个号上。
  2. 打开正文仍然转发，但**先核对归属**：不是你的对话，编号对上了也不给开。

三种状态：

  writable     正文在本席位当前这个号上，可以继续聊
  readonly     正文在另一个我们还控制着的号上（换过号、试用转付费），
               能看不能写——顶部要说明原因，允许复制
  unavailable  正文所在的号已经不能用了，这条历史永远打不开

`readonly` 和 `unavailable` 是计算结果，不是存下来的判断——号的状态会变
（换回来、被禁用），存死了就会和事实不符。只有 `unavailable` 在确认之后
落一次盘，作为「已经告诉过用户」的凭据。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Literal

from chatshare import clock, ids
from chatshare.db import Db
from chatshare.errors import NotFound

Mode = Literal["writable", "readonly", "unavailable"]


@dataclass(frozen=True)
class ConversationRef:
    conv_id: str
    title: str
    account_id: str
    mode: Mode
    updated_at: int
    # 给界面用的一句话。只有 readonly / unavailable 有。
    note: str = ""


@dataclass(frozen=True)
class NewConversation:
    conv_id: str
    owner_id: str
    account_id: str
    title: str = ""


async def record(db: Db, items: list[NewConversation]) -> None:
    """把看到的对话记进台账。已存在就只更新标题与时间，不动归属。

    归属不动是有意的：换号之后同一个对话仍属于同一个人，只是正文留在了
    旧号上。改写归属会让用户丢掉这条历史的入口。
    """
    if not items:
        return
    now = clock.now()

    def job(conn: sqlite3.Connection) -> None:
        for item in items:
            conn.execute(
                """INSERT INTO conversations(conv_id, owner_id, account_id, title, mode, created_at, updated_at)
                   VALUES (?,?,?,?, 'writable', ?, ?)
                   ON CONFLICT(conv_id) DO UPDATE SET
                     title = CASE WHEN excluded.title <> '' THEN excluded.title ELSE conversations.title END,
                     updated_at = excluded.updated_at""",
                (item.conv_id, item.owner_id, item.account_id,
                 item.title[:200], now, now),
            )

    await db.run_write(job)


async def locate(db: Db, conv_id: str, owner_id: str,
                 *, current_account_id: str | None) -> ConversationRef:
    """找一条对话，并算出它现在能不能打开。

    `current_account_id` 是这个席位当前坐着的号。传 None 表示席位已经不在了。
    """
    def job(conn: sqlite3.Connection) -> ConversationRef:
        row = conn.execute(
            """SELECT c.conv_id, c.title, c.account_id, c.mode, c.updated_at,
                      a.status AS account_status, a.egress_id
               FROM conversations c
               LEFT JOIN accounts a ON a.account_id = c.account_id
               WHERE c.conv_id = ? AND c.owner_id = ?""",
            (conv_id, owner_id),
        ).fetchone()

        # 不是你的对话，和不存在，对外表现必须一样——否则编号可以被拿来
        # 试探「有没有这条对话」。
        if row is None:
            raise NotFound("对话不存在")

        if row["mode"] == "unavailable" or row["account_status"] is None \
                or row["account_status"] == "disabled":
            return ConversationRef(row["conv_id"], row["title"], row["account_id"],
                                   "unavailable", row["updated_at"],
                                   "这条对话所在的账号已经停用，正文无法再打开。")

        if row["account_id"] == current_account_id:
            return ConversationRef(row["conv_id"], row["title"], row["account_id"],
                                   "writable", row["updated_at"])

        return ConversationRef(row["conv_id"], row["title"], row["account_id"],
                               "readonly", row["updated_at"],
                               "这条对话保存在你之前用过的账号上，可以查看和复制，不能继续发消息。")

    return await db.run_read(job)


async def list_for(db: Db, owner_id: str, *, limit: int = 100) -> list[ConversationRef]:
    """侧栏列表。只读本站台账，不访问上游。"""
    def job(conn: sqlite3.Connection) -> list[ConversationRef]:
        rows = conn.execute(
            """SELECT conv_id, title, account_id, mode, updated_at
               FROM conversations WHERE owner_id = ?
               ORDER BY updated_at DESC LIMIT ?""",
            (owner_id, limit),
        ).fetchall()
        return [ConversationRef(r["conv_id"], r["title"], r["account_id"],
                                r["mode"], r["updated_at"]) for r in rows]

    return await db.run_read(job)


async def mark_unavailable(db: Db, account_id: str) -> int:
    """把一个号上的全部对话标成打不开。号被禁用时调用。

    返回标了多少条——这个数要出现在给用户的说明里（「你有 N 条历史无法再打开」）。
    """
    def job(conn: sqlite3.Connection) -> int:
        cur = conn.execute(
            "UPDATE conversations SET mode='unavailable' WHERE account_id=? AND mode<>'unavailable'",
            (account_id,),
        )
        return cur.rowcount

    return await db.run_write(job)


async def rename(db: Db, conv_id: str, owner_id: str, title: str) -> None:
    def job(conn: sqlite3.Connection) -> None:
        cur = conn.execute(
            "UPDATE conversations SET title=?, updated_at=? WHERE conv_id=? AND owner_id=?",
            (title[:200], clock.now(), conv_id, owner_id),
        )
        if cur.rowcount == 0:
            raise NotFound("对话不存在")

    await db.run_write(job)


def owner_key_for_user(user_id: str) -> str:
    """付费与试用用户的归属键就是这个用户。"""
    return user_id
