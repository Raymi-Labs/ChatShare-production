"""切换前，把生产库里的验收残渣清掉。

**这不是洁癖，是一起已经发生过的静默丢写。**

2026-10-15 真库迁移的对账里只有一个人对不上：V2 的免费用户 `036b5334…` 搬完
之后没有免费席位。查下去，他该坐的 `56770be5…/seat-1` 上坐着我验收时造的
`boss@chatshare.invalid`。免费席位在 `(account_id, seat)` 上是唯一的
（`uniq_seat_held`），所以迁移那一句 `INSERT OR IGNORE` 没有报错，只是**没写**
——而「没写」这件事只在核对列表的最后一行露了个头。

判据只有一条，因为站点还没对外开放：**库里凡是 V2 里没有的用户，都是我们自己的
测试账号。** 所以这个工具要一份 V2 的副本（`--source`）当白名单，其余的按外键
顺序删干净：先删指着票的行（席位、补时、用量），再删票，最后删人。

**带真钱的号一个都不动。** 有人付过钱（`amount_minor > 0` 且 provider 不在测试
名单里）就跳过并打印出来等人看：一次误删比一次漏删贵得多，而这两种错在这里
只差一行代码。默认**只报不删**，`--apply` 才真的动。

    python -m carpool.purge_residue --source /tmp/v2-live.db          # 看
    python -m carpool.purge_residue --source /tmp/v2-live.db --apply  # 删

删之前先备份（`python -m carpool.backup`）——这个工具是**删数据**的那一类，
而它的证据（白名单）来自另一个库的一个副本。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

# 铺场和测试用的渠道名。真钱那一笔的 provider 是渠道自己的名字（epay），
# 不在这张名单里——所以它会把这个人拦下来。
TEST_PROVIDERS = ("free", "stage", "mock")

# **只有明确是测试的地址才删。** 这些域是保留的（RFC 2606/6761），永远解析
# 不到，所以里面的账号只可能是我们自己造的。
#
# 反过来那一半更要紧：看见一个**不认识的**地址时，默认是留。2026-10-15 真库上
# 就有两个这样的：`wy3102187159@163.com`（自己人，真付了 ¥12）和
# `cstl850c0u@maxxspace.com`（没有订单、没有票，但一看就是真人注册的临时邮箱）。
# 留着它只占一行；删了就是把一个真人的账号弄没了——这两种错的代价差得很远，
# 所以判据要往「留」那一侧倒。
TEST_DOMAINS = ("@chatshare.invalid", "@chatshare.test", "@example.test",
                "@example.com")


def is_test_address(email: str) -> bool:
    return any(str(email).endswith(domain) for domain in TEST_DOMAINS)


def kept_ids(source: Path) -> set[str]:
    """V2 副本里的全部 user_id —— 白名单。

    只读打开（`mode=ro`）：这一份是**判据**，它自己不能被这次清理改动。
    """
    conn = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    try:
        return {str(row[0]) for row in conn.execute("SELECT user_id FROM users")}
    finally:
        conn.close()


def find_residue(conn: sqlite3.Connection, keep: set[str]) -> list[dict]:
    """库里不在 V2 的那些人。"""
    return [dict(row) for row in
            conn.execute("SELECT user_id, email, status FROM users")
            if str(row["user_id"]) not in keep]


def money_holders(conn: sqlite3.Connection, users: list[dict]) -> list[str]:
    """这些人里有谁付过真钱。有就不删——`provider` 不在测试名单里就算。"""
    marks = ",".join("?" * len(TEST_PROVIDERS))
    out = []
    for user in users:
        paid = conn.execute(
            f"""SELECT COUNT(*) FROM orders
                WHERE user_id=? AND amount_minor>0 AND provider NOT IN ({marks})""",
            (user["user_id"], *TEST_PROVIDERS)).fetchone()[0]
        if paid:
            out.append(str(user["email"]))
    return out


def purge(conn: sqlite3.Connection, users: list[dict]) -> list[tuple[str, int]]:
    """按外键顺序删。返回 `[(做了什么, 几行)]`，顺序就是外键顺序。

    **票在两张临时表里流转**（`purge_users` / `purge_ents` / `purge_seats`），
    不写成几百个占位符的 `IN (...)`：那个人数在切换那天是三位数，而 SQLite 的
    参数上限是四位数——今天够，但这不是一个应该靠人数来保证的东西。
    """
    conn.execute("CREATE TEMP TABLE purge_users(user_id TEXT PRIMARY KEY)")
    conn.executemany("INSERT INTO purge_users(user_id) VALUES (?)",
                     [(u["user_id"],) for u in users])
    conn.execute("""CREATE TEMP TABLE purge_ents(entitlement_id TEXT PRIMARY KEY)""")
    conn.execute("""INSERT INTO purge_ents(entitlement_id)
                    SELECT entitlement_id FROM entitlements
                    WHERE user_id IN (SELECT user_id FROM purge_users)""")
    conn.execute("CREATE TEMP TABLE purge_seats(account_id TEXT, seat TEXT, binding_id TEXT)")
    conn.execute("""INSERT INTO purge_seats(account_id, seat, binding_id)
                    SELECT account_id, seat, 'b-' || id FROM seat_bindings
                    WHERE entitlement_id IN (SELECT entitlement_id FROM purge_ents)""")

    steps = (
        # 进场票据是短命的凭据行，但删人不删它会把外键挂空。
        ("进场票据", "DELETE FROM entry_tickets WHERE user_id IN "
                     "(SELECT user_id FROM purge_users)"),
        ("席位", "DELETE FROM seat_bindings WHERE entitlement_id IN "
                 "(SELECT entitlement_id FROM purge_ents)"),
        ("补时", "DELETE FROM compensations WHERE entitlement_id IN "
                 "(SELECT entitlement_id FROM purge_ents)"),
        # 用量计数按 (号, 位子) 记，不认人。删掉的位子上留着的计数，
        # 下一个坐上这个位子的人会继承——那不是他的额度。
        ("用量计数", """DELETE FROM usage_counters WHERE EXISTS (
                          SELECT 1 FROM purge_seats s
                          WHERE s.account_id=usage_counters.account_id
                            AND s.seat=usage_counters.seat
                            AND (s.binding_id=usage_counters.binding_id OR
                                (usage_counters.binding_id='' AND NOT EXISTS (
                                  SELECT 1 FROM seat_bindings b WHERE b.account_id=s.account_id
                                  AND b.seat=s.seat AND b.state IN ('active','retained')))))"""),
        ("会话归属", "DELETE FROM conversations WHERE user_id IN "
                     "(SELECT user_id FROM purge_users)"),
        ("订单", "DELETE FROM orders WHERE user_id IN "
                 "(SELECT user_id FROM purge_users)"),
        ("票", "DELETE FROM entitlements WHERE user_id IN "
               "(SELECT user_id FROM purge_users)"),
        ("登录会话", "DELETE FROM sessions WHERE user_id IN "
                     "(SELECT user_id FROM purge_users)"),
        ("邮件令牌", "DELETE FROM email_tokens WHERE user_id IN "
                     "(SELECT user_id FROM purge_users)"),
        ("公告已读", "DELETE FROM announcement_reads WHERE user_id IN "
                     "(SELECT user_id FROM purge_users)"),
        ("注销申请", "DELETE FROM deletion_requests WHERE user_id IN "
                     "(SELECT user_id FROM purge_users)"),
        # 登录事件认的是邮箱，不认 user_id。
        ("登录事件", """DELETE FROM login_events WHERE email IN (
                          SELECT email FROM users
                          WHERE user_id IN (SELECT user_id FROM purge_users))"""),
        ("用户", "DELETE FROM users WHERE user_id IN "
                 "(SELECT user_id FROM purge_users)"),
    )
    done = []
    for name, sql in steps:
        cur = conn.execute(sql)
        done.append((name, cur.rowcount))
    return done


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="清掉生产库里的验收残渣")
    parser.add_argument("--source", required=True, help="V2 库的副本（白名单）")
    parser.add_argument("--db", default="/state/carpool.db")
    parser.add_argument("--apply", action="store_true", help="真的删；不加只报")
    args = parser.parse_args(argv)

    source = Path(args.source)
    if not source.exists():
        print(f"没有这个文件：{source}", file=sys.stderr)
        return 2

    conn = sqlite3.connect(args.db, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.isolation_level = None
    conn.execute("PRAGMA foreign_keys=ON")
    keep = kept_ids(source)
    everyone = [dict(row) for row in conn.execute("SELECT user_id FROM users")]
    residue = find_residue(conn, keep)
    holders = money_holders(conn, residue)

    print(f"V2 有 {len(keep)} 个人；库里现在有 {len(everyone)} 个用户，"
          f"其中不在 V2 的 {len(residue)} 个")
    for user in residue[:40]:
        print(f"  {user['user_id']}  {user['email']}  {user['status']}")
    if len(residue) > 40:
        print(f"  …还有 {len(residue) - 40} 个")

    holders = money_holders(conn, residue)
    unknown = [str(user["email"]) for user in residue
               if not is_test_address(user["email"])]
    if holders:
        print(f"**这 {len(holders)} 个人付过钱，一个都不动：**")
        for email in holders:
            print("  " + email)
    if unknown:
        print(f"**这 {len(unknown)} 个地址我不认识，也不动（要删得先说明它是什么）：**")
        for email in unknown:
            print("  " + email)

    spared = set(holders) | set(unknown)
    residue = [user for user in residue if str(user["email"]) not in spared]
    print(f"要删的 {len(residue)} 个（白名单外的测试地址）")

    if not args.apply:
        print("（只报不删。加 --apply 才真的清；清之前先备份。）")
        conn.close()
        return 0

    conn.execute("BEGIN")
    conn.execute("PRAGMA defer_foreign_keys=ON")     # 单据和票互相指着
    try:
        for name, rows in purge(conn, residue):
            print(f"  删 {name} {rows} 行")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    print("外键检查:", conn.execute("PRAGMA foreign_key_check").fetchall() or "干净")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
