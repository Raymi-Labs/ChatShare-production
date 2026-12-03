"""请求日志兼容接口：新明细保留 14 天，按请求号检索。

## 为什么不只是往 stdout 打日志

`docker logs` 会被轮转、不能按字段检索，而且**和用户手里那个号对不上**。
用户看到「出错了」时会念一个号给客服，客服拿这个号要能查到那一次请求，
以及它在镜像那边对应的那一次发送——两件事在两个进程里，只有落在一张表上
才连得起来。

## 记什么、不记什么

一行一次：谁、什么时候、什么动作、成没成、用了多久、失败了是哪一步。
**不记请求体和响应体**：里面有密码、票据、对话内容。定位「哪一步失败了」
需要的是动作 + 状态码 + 用时，不需要内容本身。这条是硬规矩——
日志表是权限最低的那类数据，而一旦开始记内容，它就成了最敏感的。

## 写日志不能挡住回答

新采集先在线程中提交独立持久缓冲，再由日志写入器投影到 request_log。
缓冲提交成功才算可靠接收；失败有拒收计数，不占用业务写事务。

## 14 天

新明细按 LOG-01 的 14 天策略清理。历史业务库仍可只读查询；
search_on/failures_on 使用统一日志适配器，不迁移或删除旧表。
"""
from __future__ import annotations

import sqlite3

from . import clock

SITE = "site"
MIRROR = "mirror"

# 动作名。
HTTP = "http"
CHAT_SEND = "chat.send"
CHAT_ENTER = "chat.enter"


def record_on(conn: sqlite3.Connection, source: str, action: str, ok: bool,
              request_id: str = "", actor: str = "", ms: int = 0,
              detail: str = "", at: int | None = None) -> None:
    at = clock.now() if at is None else at
    conn.execute(
        """INSERT INTO request_log(at, source, request_id, actor, action, ok,
                                   ms, detail)
           VALUES (?,?,?,?,?,?,?,?)""",
        (at, source[:16], str(request_id)[:64], str(actor)[:120], action[:40],
         1 if ok else 0, int(ms), str(detail)[:300]),
    )


def search_on(conn: sqlite3.Connection, q: str = "",
              limit: int = 200) -> list[sqlite3.Row]:
    """按请求号 / 路径片段 / 用户搜。最近的在前。

    **一次请求号查出来的是两边的行**：业务站那一次（`source='site'`）和
    镜像那边对应的发送（`source='mirror'`）。这就是把请求号传下去的意义。
    """
    from .observability.storage import query_connection
    conn = query_connection(conn)
    if not q:
        return conn.execute(
            "SELECT * FROM request_log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    # 请求号里可能有 `%`（它是随机串，但用户抄错也可能抄成一个百分号）。
    needle = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    return conn.execute(
        """SELECT * FROM request_log
           WHERE request_id LIKE ? ESCAPE '\\' OR actor LIKE ? ESCAPE '\\'
              OR detail LIKE ? ESCAPE '\\'
           ORDER BY id DESC LIMIT ?""",
        (needle, needle, needle, limit),
    ).fetchall()


def failures_on(conn: sqlite3.Connection, limit: int = 100) -> list[sqlite3.Row]:
    """失败的那些。值班时先看这一页。"""
    from .observability.storage import query_connection
    conn = query_connection(conn)
    return conn.execute(
        """SELECT * FROM request_log WHERE ok=0
           ORDER BY id DESC LIMIT ?""",
        (limit,),
    ).fetchall()


def purge_on(conn: sqlite3.Connection, at: int, keep_days: int = 14) -> int:
    cur = conn.execute("DELETE FROM request_log WHERE at < ?",
                       (at - keep_days * clock.DAY,))
    return cur.rowcount
