"""把坐在**暂停的免费车**上的免费乘客，摊到还活着的免费车上。

    docker exec carpool python -m carpool.spread_free            # 只出计划
    docker exec carpool python -m carpool.spread_free --apply    # 真的搬

## 为什么要有它

用户 2026-10-16 定免费池的口径是「不管有多少免费用户，都均摊到这些免费的号池上」。
迁移把 107 个免费乘客**原样**留在了他们在 V2 坐的那辆车上，而那 17 辆车的凭据
是死的——他们看到的是「这辆车的号暂时不可用」，也就是**根本用不了**。
活着的免费车有 5 辆，之前每辆上限 14 人（= 70 个位子），装不下 107 个人；
现在免费车不设每车上限了（`allocate.has_room_on`），5 辆刚好摊得下，每辆二十来个。

**它不做健康判断。** 哪辆车算活的由 `accounts.status` 说了算，而那一列是
运营手动设的——这正是「号池健康自动化」被划到本期之外的那条线。这个脚本只做
一件事：把已经在暂停车上的人，挪到**已经被标成 active** 的车上。

## 为什么默认只出计划

一次搬 107 个真人。`--apply` 才写库，因为它会改所有人的席位（连带镜像那一侧
的清理）。计划里每一条都能对到人、旧车、新车、新位子号。

## 搬过去之后他们丢什么

丢的是**旧车上的可写权**（那些对话被标成只读，仍读得到）——而他们现在的状态是
一辆死车，读都读不到。免费乘客的旧对话本来就按 Q88 统一只读，所以这一趟
没有额外损失。
"""
from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
from collections import Counter

from . import allocate, clock, free
from .config import settings


def _stranded_on(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """坐在**非 active** 免费车上的免费乘客。"""
    return conn.execute(
        """SELECT e.entitlement_id, e.user_id, b.seat, b.account_id, a.status
             FROM entitlements e
             JOIN seat_bindings b ON b.entitlement_id = e.entitlement_id
             JOIN accounts a ON a.account_id = b.account_id
            WHERE e.tier = 'free' AND e.state <> 'revoked'
              AND b.state IN ('active', 'retained')
              AND a.status <> 'active'
            ORDER BY b.account_id, b.seat""").fetchall()


def spread_on(conn: sqlite3.Connection, actor: str = "spread-free") -> list[dict]:
    """在**当前这个事务里**真的搬一遍，返回 Before/After。

    计划与执行走同一段代码，区别只在调用方最后 COMMIT 还是 ROLLBACK ——
    这是有意的：规划要是自己另写一遍「挑哪辆车、哪个位子」，两份实现迟早不一样，
    而那种不一样只有在写库之后才会被发现。这里走的是产品自己那条路
    （`allocate.pick_on` 挑人最少的那辆、`next_seat_on` 取最低的空位号），
    而 `admin.move_account_on` 就是后台那个「换号」按钮按下去跑的同一段代码。
    """
    from . import admin
    moves: list[dict] = []
    for row in _stranded_on(conn):
        old = admin.move_account_on(conn, row["entitlement_id"],
                                    _pick(conn), actor, clock.now())
        if old is None:
            continue                       # 本来就没有旧席位，没什么可搬的
        moves.append({"entitlement_id": row["entitlement_id"],
                      "user_id": row["user_id"],
                      "was": f"{old.account_id[:12]}/{old.seat}",
                      "now": f"{_where(conn, row['entitlement_id'])}"})
    return moves


def _pick(conn: sqlite3.Connection) -> str:
    return allocate.pick_on(conn, "free", free.FREE_SEATS, purpose="free")


def _where(conn: sqlite3.Connection, entitlement_id: str) -> str:
    row = conn.execute(
        """SELECT account_id, seat FROM seat_bindings
            WHERE entitlement_id=? AND state IN ('active','retained')""",
        (entitlement_id,)).fetchone()
    if row is None:
        return "?"
    return f"{row['account_id'][:12]}/{row['seat']}"


def released_of(moves: list[dict]) -> list[tuple[str, str]]:
    """搬走之后要去通知镜像的那些旧席位（`account_id`, `seat`）。"""
    return [(m["was"].split("/")[0], m["was"].split("/")[1]) for m in moves]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="把免费乘客摊到活着的免费车上")
    parser.add_argument("--db", default=settings.db_path)
    parser.add_argument("--apply", action="store_true",
                        help="真的写库（默认只打印计划）")
    args = parser.parse_args(argv)

    conn = sqlite3.connect(args.db, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.isolation_level = None
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("BEGIN")
    # 订单和权益互相指着（见 `stage_acceptance`），外键推迟到 COMMIT 再查。
    conn.execute("PRAGMA defer_foreign_keys=ON")
    try:
        stranded = _stranded_on(conn)
        if not stranded:
            print("没有需要搬的人：暂停的免费车上一个人都没有。")
            conn.execute("ROLLBACK")
            return 0
        moves = spread_on(conn)
        landed: Counter[str] = Counter(m["now"].split("/")[0] for m in moves)
        print(f"要搬 {len(moves)} 个人，落到 {len(landed)} 辆活着的车上：")
        for account_id, n in landed.most_common():
            print(f"  {account_id}  接 {n} 人")
        for move in moves[:10]:
            print(f"  {move['entitlement_id']}  {move['was']} -> {move['now']}")
        if len(moves) > 10:
            print(f"  …（共 {len(moves)} 条）")
        if not args.apply:
            conn.execute("ROLLBACK")
            print("\n**只是计划，已经回滚。** 加 --apply 才真的写库。")
            return 0
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise

    print(f"已搬 {len(moves)} 人，外键检查："
          f"{conn.execute('PRAGMA foreign_key_check').fetchall() or '干净'}")
    # **放座通知在事务外面发**：一次网络往返，而写事务是串行的。
    # 不发的话，下一个人拿到那个位子就会看到前一个人的对话。
    if moves:
        from . import mirror
        for account_id, seat in released_of(moves):
            try:
                asyncio.run(mirror.released(seat, account_id))
            except Exception as exc:      # 通知失败不该把已经做成的搬迁说成没做
                print(f"  放座通知没送到 {account_id}/{seat}：{exc}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
