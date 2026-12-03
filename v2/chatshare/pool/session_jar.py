"""把出网会话里积累的整包 cookie 快照回库（对齐 v1 的 `frontend_sync` 缓存）。

为什么要落库：jar 是**进程内**的（`client._sessions`），而我们经常重启
（每一次部署都是）。不落库的话，上游刚给我们的放行票据会在重启后蒸发，
下一个用户撞上的就是挑战页——而那正是「页面看着在、发消息毫无反应」的样子。
v1 把它存在自己的 frontend 缓存里，命名也很直白：「整包返回的 jar，
其中也包含设备 cookie」。

两条纪律：

* **变了才写。** 凭据是「轮换即新增一行、旧行退休」的写法，每轮都写会在
  `account_credentials` 里一天堆几百行垃圾。上游偶尔才下发新 cookie，
  所以绝大多数轮次是空操作。
* **会话令牌本身不进 jar。** 它是 `sess` 那份凭据的事，`credentials.cookies_of`
  也总是让 `sess` 覆盖 jar。搬进 jar 只会产生第二份可能过期的副本。
"""
from __future__ import annotations

import json
import sqlite3

from chatshare import clock
from chatshare.db import Db
from chatshare.pool import accounts
from chatshare.upstream import client
from chatshare.upstream.credentials import SESSION_COOKIE, JAR_KIND


def _without_session_token(jar: dict[str, str]) -> dict[str, str]:
    """去掉会话令牌（含分片的 `.0/.1`）——那是 `sess` 凭据的事。"""
    return {name: value for name, value in jar.items()
            if name != SESSION_COOKIE and not name.startswith(SESSION_COOKIE + ".")}


def _same(left: str, right: str) -> bool:
    """两份 jar 是不是同一包。JSON 的键序不该算成变化。"""
    try:
        return json.loads(left) == json.loads(right)
    except ValueError:
        return False


async def snapshot(db: Db, *, at: int | None = None) -> int:
    """把每个有活跃会话的账号的整包 cookie 写回库。返回写了几个。"""
    now = clock.now() if at is None else at
    saved = 0
    for account_id in client.known_accounts():
        jar = _without_session_token(client.jar_of(account_id))
        if not jar:
            continue
        payload = json.dumps(jar, ensure_ascii=False, sort_keys=True)
        stored = await _stored(db, account_id)
        if stored is not None and _same(stored, payload):
            continue
        await accounts.put_credential(db, account_id, JAR_KIND, payload, at=now)
        saved += 1
    return saved


async def _stored(db: Db, account_id: str) -> str | None:
    def job(conn: sqlite3.Connection) -> str | None:
        row = conn.execute(
            "SELECT secret FROM account_credentials WHERE account_id=? AND kind=?"
            " AND retired_at IS NULL ORDER BY version DESC LIMIT 1",
            (account_id, JAR_KIND),
        ).fetchone()
        return None if row is None else str(row[0])

    return await db.run_read(job)
