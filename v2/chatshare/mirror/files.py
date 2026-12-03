"""上传代发与文件归属（方案 3.6 的「不透明句柄」）。

两件事必须由我们代做，不能把地址交给用户：

1. **上传**：上游返回的是带签名的**可写**地址。交给用户，他就能绕过我们往这个
   共享账号里塞任意内容（包括直接构造消息）。所以用户拿到的是句柄，
   真地址只存在服务端，PUT 由我们转发，并且走这个号固定的出口。
2. **下载**：上游的下载地址同样带签名，而且**只认账号不认人**。同一个号上
   用户 A 的文件，用户 B 拿到编号就能取。

归属怎么判：**只有在我们这里登记过的文件才准下载**，登记必须带上归属人。
上传的文件在上传时就登记；模型生成的文件（图片、附件）在生成返回时登记。
没登记的一律拒绝——这是默认拒绝在文件上的同一条规则。

登记这一步是整个模块的安全边界。少登记一处，那一类文件就对全车人可见。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from chatshare import clock, ids
from chatshare.db import Db
from chatshare.errors import Denied, NotFound

# 句柄有效期。上游的签名地址本身就是短期的，句柄跟着它走。
UPLOAD_TTL = 30 * 60


@dataclass(frozen=True)
class UploadTicket:
    handle: str
    expires_at: int


@dataclass(frozen=True)
class FileRef:
    upstream_id: str
    account_id: str
    name: str


async def open_upload(db: Db, owner_id: str, account_id: str, name: str) -> UploadTicket:
    """开一张上传票。此时还没拿到上游地址——那一步由调用方带凭据去要，
    拿到之后用 `attach_upstream` 补上。"""
    handle = "f_" + ids.token()[:24]
    now = clock.now()
    expires_at = now + UPLOAD_TTL

    def job(conn: sqlite3.Connection) -> None:
        conn.execute(
            """INSERT INTO file_handles(handle, owner_id, account_id, name, state, created_at, expires_at)
               VALUES (?,?,?,?, 'pending', ?, ?)""",
            (handle, owner_id, account_id, name[:200], now, expires_at),
        )

    await db.run_write(job)
    return UploadTicket(handle, expires_at)


async def attach_upstream(db: Db, handle: str, owner_id: str, *,
                          upstream_id: str, upload_url: str) -> None:
    """把上游的真实地址挂到句柄上。地址是凭据类内容，只进库，不进日志。"""
    def job(conn: sqlite3.Connection) -> None:
        cur = conn.execute(
            """UPDATE file_handles SET upstream_id=?, upload_url=?
               WHERE handle=? AND owner_id=? AND state='pending'""",
            (upstream_id, upload_url, handle, owner_id),
        )
        if cur.rowcount == 0:
            raise NotFound("上传句柄不存在或已过期")

    await db.run_write(job)


async def relay_target(db: Db, handle: str, owner_id: str) -> tuple[str, str]:
    """取句柄背后的真实地址和目标账号。**这是本模块唯一泄露真地址的出口**。

    只返回给服务端自己的代发逻辑，绝不进任何响应体。
    """
    def job(conn: sqlite3.Connection) -> tuple[str, str]:
        row = conn.execute(
            "SELECT upload_url, account_id, expires_at, state FROM file_handles "
            "WHERE handle=? AND owner_id=?",
            (handle, owner_id),
        ).fetchone()
        if row is None:
            raise NotFound("上传句柄不存在")
        if row["state"] != "pending" or row["expires_at"] <= clock.now():
            raise Denied("上传句柄已过期，请重新选择文件")
        return row["upload_url"], row["account_id"]

    return await db.run_read(job)


async def mark_uploaded(db: Db, handle: str, owner_id: str) -> None:
    def job(conn: sqlite3.Connection) -> None:
        conn.execute(
            "UPDATE file_handles SET state='uploaded' WHERE handle=? AND owner_id=? AND state='pending'",
            (handle, owner_id),
        )

    await db.run_write(job)


async def register_generated(db: Db, owner_id: str, account_id: str,
                             upstream_ids: list[str]) -> int:
    """登记模型生成的文件（图片、附件）。

    生成链路拿到响应后必须调它——**漏调这一处，生成的图片就对同车所有人可见**。
    返回新登记了几个，调用方可以据此发现「响应里出现了没登记的文件」。
    """
    if not upstream_ids:
        return 0
    now = clock.now()

    def job(conn: sqlite3.Connection) -> int:
        added = 0
        for uid in upstream_ids:
            cur = conn.execute(
                """INSERT OR IGNORE INTO file_handles(
                       handle, owner_id, account_id, upstream_id, state, created_at, expires_at)
                   VALUES (?,?,?,?, 'delivered', ?, ?)""",
                ("f_" + ids.token()[:24], owner_id, account_id, uid, now, now + 86400),
            )
            added += cur.rowcount
        return added

    return await db.run_write(job)


async def assert_owned(db: Db, owner_id: str, upstream_id: str) -> FileRef:
    """下载前的归属校验。

    没登记过的文件一律拒绝，**不是「查不到就放行」**。上游只认账号，
    放行等于把同车别人的文件给他。
    """
    def job(conn: sqlite3.Connection) -> FileRef:
        row = conn.execute(
            "SELECT upstream_id, account_id, name FROM file_handles "
            "WHERE upstream_id=? AND owner_id=? LIMIT 1",
            (upstream_id, owner_id),
        ).fetchone()
        if row is None:
            raise NotFound("文件不存在")
        return FileRef(row["upstream_id"], row["account_id"], row["name"])

    return await db.run_read(job)


async def sweep_expired(db: Db) -> int:
    """清掉过期句柄。后台任务调用。

    只删 pending 的：已送达的登记项要留着做归属校验，它不含任何凭据。
    """
    now = clock.now()

    def job(conn: sqlite3.Connection) -> int:
        cur = conn.execute(
            "DELETE FROM file_handles WHERE state='pending' AND expires_at <= ?", (now,))
        conn.execute(
            "UPDATE file_handles SET upload_url='' WHERE state='uploaded' AND expires_at <= ?",
            (now,))
        return cur.rowcount

    return await db.run_write(job)
