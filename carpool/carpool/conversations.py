"""镜像写回来的两样东西：哪条对话属于哪个席位，以及每个席位用了多少。

## 为什么镜像写、业务站读

归属只能由**看得见创建过程的那一方**写下，而那是镜像。所以这张表是镜像写、
业务站读——后台要看某人有哪些对话、换号时要把旧对话改成只读，读的都是它。

镜像不连业务库，所以它是通过内部接口写回来的（`routes_internal.py`），
而**本地那份仍然是运行时的真相**：DB 是它的持久副本。丢一次写入不该让归属
消失，重启一次也不该让归属消失——两边合起来才是完整的答案（见 `hydrate`）。

## 标题是顺手带上的，不是必须的

`title` 在创建那一刻是**没有**的：新建对话的 id 只出现在发送那一跳的流里，
而那一刻上游还没有标题。标题要等到侧栏列出它。所以：

  * 第一次写入只有 id、号和席位；
  * 镜像在**列侧栏**时看到标题，再补一次（`titles_on`）。

**绝不存正文**（PRD Q56）：标题、时间、归属、可写还是只读，就这些。

## 席位必须还在，否则拒绝

`user_id` 是从 (号, 席位) 反查当前绑定得到的，而这张表的外键要求它真实存在。
查不到（席位已经放掉了，比如这个人退了款）就**拒绝**并记一条日志：宁可这条
记录不进库，也不要给一个不存在的用户记归属——那会让后台显示出错的人。

用户那边不受影响：本地账本还记着，他看得到的还是他自己那些对话。
"""
from __future__ import annotations

import sqlite3

from . import clock
from .db import one
from .seats import HELD

WRITABLE = "writable"
READONLY = "readonly"
UNAVAILABLE = "unavailable"


def user_on(conn: sqlite3.Connection, account_id: str, seat: str) -> str | None:
    """谁现在坐在这个号上的这个席位。查不到返回 None（席位已经放掉了）。"""
    row = one(conn, """SELECT e.user_id AS user_id FROM seat_bindings b
                       JOIN entitlements e ON e.entitlement_id = b.entitlement_id
                       WHERE b.account_id=? AND b.seat=?
                         AND b.state IN ('active', 'retained')
                       ORDER BY b.id DESC LIMIT 1""", account_id, seat)
    return str(row["user_id"]) if row is not None else None


def binding_on(conn, account_id: str, seat: str, binding_id: str | None = None):
    return one(conn, """SELECT b.id, e.user_id FROM seat_bindings b
        JOIN entitlements e ON e.entitlement_id=b.entitlement_id
        WHERE b.account_id=? AND b.seat=? AND b.state IN ('active','retained')
        AND (? IS NULL OR 'b-' || b.id=?)""", account_id, seat, binding_id, binding_id)


def bindings_on(conn, account_id: str) -> dict[str, str]:
    return {r["seat"]: f"b-{r['id']}" for r in conn.execute(
        "SELECT id,seat FROM seat_bindings WHERE account_id=? AND state IN ('active','retained')",
        (account_id,))}


def claim_on(conn: sqlite3.Connection, account_id: str, seat: str, conv_id: str,
             at: int | None = None, *, binding_id: str | None = None) -> bool:
    """记下这条对话属于这个号上的这个席位。**先到先得**。

    返回是否真的写进去了。已经有人认领过就返回 False——第一次认领赢，
    因为一条对话是在**一次发送**里创建的，而那一次发送只属于一个席位。
    第二次认领要么是重试，要么是别人伸手，两种都不该改归属。

    席位查不到用户时返回 False（见模块文档）。
    """
    at = clock.now() if at is None else at
    conv_id = conv_id[:64]
    if not conv_id:
        return False
    binding = binding_on(conn, account_id, seat, binding_id)
    if binding is None:
        return False
    cur = conn.execute(
        """INSERT INTO conversations(conv_id, user_id, account_id, seat, title,
                                     mode, created_at, last_seen_at, binding_id)
           VALUES (?,?,?,?,'',?,?,?,?)
           ON CONFLICT(conv_id) DO NOTHING""",
        (conv_id, binding["user_id"], account_id, seat, WRITABLE, at, at, f"b-{binding['id']}"),
    )
    return cur.rowcount == 1


def titles_on(conn: sqlite3.Connection, account_id: str, seat: str,
              titles: dict[str, str], at: int | None = None, *, binding_id: str | None = None) -> int:
    """补标题，顺带把 `last_seen_at` 推到这次看到它的时刻。

    只动**属于这个席位**的行：标题是镜像从侧栏里读到的，而侧栏是过滤过的，
    所以它看到的每一条都该是它的。但「该是」不是「是」——条件写在 SQL 里，
    一条都不许跨席位改。
    """
    at = clock.now() if at is None else at
    binding = binding_on(conn, account_id, seat, binding_id)
    if binding is None:
        return 0
    changed = 0
    for conv_id, title in titles.items():
        cur = conn.execute(
            """UPDATE conversations SET title=?, last_seen_at=?
               WHERE conv_id=? AND account_id=? AND seat=? AND binding_id=?""",
            (str(title)[:200], at, str(conv_id)[:64], account_id, seat, f"b-{binding['id']}"),
        )
        changed += cur.rowcount
    return changed


def owned_on(conn: sqlite3.Connection, account_id: str, *, scoped: bool = False) -> dict[str, str]:
    """这个号上全部归属：`{conv_id: seat}`，**和本地账本文件同一个形状**。

    镜像启动时用它补回本地那份账本——本地文件丢了不该等于归属丢了，
    否则一次磁盘事故就变成一次泄漏（所有人退回号主名下）。

    **按号取，不按席位取**：本地账本就是一个号一个文件，一次问清一个号
    比按席位问五次少四次往返，而形状一样就不用在这里再翻译一遍。

    **不返回 `unavailable` 的**：换号之后的旧对话（PRD 05 Q53）已经不属于
    这个人「自己的」那一份，补回去只会让侧栏多出一条点不开的条目。
    """
    rows = conn.execute(
        """SELECT c.conv_id, c.seat, c.binding_id FROM conversations c
           JOIN seat_bindings b ON c.binding_id='b-' || b.id
           JOIN entitlements e ON e.entitlement_id=b.entitlement_id
           WHERE c.account_id=? AND c.mode<>? AND b.state IN ('active','retained')
             AND c.user_id=e.user_id AND c.account_id=b.account_id AND c.seat=b.seat""",
        (account_id, UNAVAILABLE),
    ).fetchall()
    return {str(row["conv_id"]): str(row["seat"]) + ("@" + row["binding_id"] if scoped else "") for row in rows}


def released_on(conn: sqlite3.Connection, account_id: str) -> dict[str, int]:
    """这个号上每个席位**最后一次换人**是什么时候（毫秒）。

    镜像的账本里记着这个（放座时写下），而它是**进门凭证的作废依据**：签在
    放座之前的凭证一律无效，否则上一位乘客的凭证签名有效、没过期、席位号相同，
    他就能读到下一位买家的会话。

    所以本地账本丢了之后光把归属补回来是不够的：`released` 是空的，等于把
    所有老凭证一起复活。而这个时刻业务站本来就有——`seat_bindings.released_at`
    就是放座的那一刻，它是这个事实的来源。秒转毫秒，和镜像那边的单位对齐。
    """
    rows = conn.execute(
        """SELECT seat, MAX(released_at) AS at FROM seat_bindings
           WHERE account_id=? AND released_at > 0 GROUP BY seat""",
        (account_id,),
    ).fetchall()
    return {str(row["seat"]): int(row["at"]) * 1000 for row in rows}


def for_user_on(conn: sqlite3.Connection, user_id: str) -> list[sqlite3.Row]:
    """某人全部的对话记录。管理后台用（里程碑 7），现在先放在这里。"""
    return conn.execute(
        """SELECT * FROM conversations WHERE user_id=?
           ORDER BY last_seen_at DESC""",
        (user_id,),
    ).fetchall()


# ---------------------------------------------------------------- 用量


def record_usage_on(conn: sqlite3.Connection, account_id: str, seat: str,
                    feature: str, used: int, window_key: str = "",
                    at: int | None = None, *, binding_id: str | None = None) -> None:
    """记下一个席位在这个窗口里用掉多少。

    **是覆盖不是累加**：镜像报的是它自己那份计数器的当前值，而累加会让
    两条路径（镜像记一次、这里再加一次）把同一个回合算两遍。
    """
    at = clock.now() if at is None else at
    binding = binding_on(conn, account_id, seat, binding_id)
    if binding_id is not None and binding is None:
        return
    identity = f"b-{binding['id']}" if binding else ""
    conn.execute(
        """INSERT INTO usage_counters(account_id, seat, feature, window_key,
                                      used, updated_at, binding_id)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(account_id, seat, feature, window_key)
           DO UPDATE SET used=excluded.used, updated_at=excluded.updated_at, binding_id=excluded.binding_id""",
        (account_id, seat, feature[:40], window_key[:64], int(used), at, identity),
    )


def usage_on(conn: sqlite3.Connection, account_id: str, *, scoped: bool = False) -> dict[tuple[str, str, str], int]:
    """这个号上每个席位的计数：`{(席位, 功能, 窗口): 用量}`。镜像启动时读回。"""
    rows = conn.execute(
        """SELECT u.* FROM usage_counters u WHERE account_id=? AND
        (NOT ? OR EXISTS (SELECT 1 FROM seat_bindings b WHERE
        u.binding_id='b-' || b.id AND b.account_id=u.account_id AND b.seat=u.seat
        AND b.state IN ('active','retained')))""",
        (account_id, scoped),
    ).fetchall()
    return {(str(r["seat"]) + ("@" + r["binding_id"] if scoped else ""), str(r["feature"]), str(r["window_key"])): int(r["used"])
            for r in rows}


def usage_for_user_on(conn: sqlite3.Connection, user_id: str) -> list[sqlite3.Row]:
    """某人现在能看到的计数：`(entitlement_id, feature, used, updated_at)`。

    **从席位绑定反查，不按 (号, 席位) 直接查。** 计数表里的席位号是裸的
    `seat-2`，而「谁是 seat-2」在席位绑定表里。先查计数再问「这个席位是谁的」
    会有一个窗口：位子刚放掉、计数还在，那一行就会被算到别人头上。
    从绑定出发，这个窗口不存在——查不到绑定就查不到计数。

    `state='active'` 和绑定的两种 HELD 状态都要：保留期内的人**看得到**自己
    上一段用量的最后状态，只是用不了。给他看一个空页面会让「我刚用了 3 次
    深度研究」变成一个说不清的事。

    **作废的权益不算**（退干净了的那张票）：它的席位早就放给下一个人了，
    而下一轮用量是那个人的。
    """
    return conn.execute(
        f"""SELECT b.entitlement_id AS entitlement_id, u.feature AS feature,
                   u.used AS used, u.updated_at AS updated_at,
                   u.window_key AS window_key
            FROM seat_bindings b
            JOIN entitlements e ON e.entitlement_id = b.entitlement_id
            JOIN usage_counters u ON u.account_id = b.account_id
                                 AND u.seat = b.seat AND u.binding_id = 'b-' || b.id
            WHERE e.user_id = ? AND e.state <> 'revoked'
              AND b.state IN ({','.join('?' * len(HELD))})
            ORDER BY u.updated_at DESC""",
        (user_id, *HELD),
    ).fetchall()
