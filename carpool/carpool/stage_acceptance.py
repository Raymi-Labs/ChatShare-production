"""真机验收的铺场与收场。

**它放在包里，不在 `tools/`**：Dockerfile 只 `COPY carpool/`，而这个命令要在
**容器里**跑（库在那儿）。放 `tools/` 的后果实测过两次：部署一重建镜像，
`/app/tools` 就没了，于是铺场静默失败——走查报的是「这个账号没有可用的票」，
而那看起来像是账号的问题。

    docker exec carpool python -m carpool.stage_acceptance stage
    docker exec carpool python -m carpool.stage_acceptance clean

为什么要有这一份：真机验收需要几个**有票、能进聊天**的测试号，而在生产上
弄出这种号只有两条路——真付一笔钱（不该为了测试花用户的钱），或者直接往库里
写。直接写是对的，但它必须满足两件事，否则就是在污染生产数据：

1. **只能碰测试邮箱。** 这个脚本只认 `@chatshare.invalid` 结尾的地址，
   别的地址一律拒绝——一次手滑改到真实客户的票，是这里最贵的错误。
2. **铺的东西必须能干净地收掉**（`clean`）。铺出来的「已付款」订单会进
   营业额那一栏，而那个数字是要给人看的。

会话 id 写进 `/tmp/walks/`，**不打印**：它是凭据。
"""
from __future__ import annotations

import argparse
import pathlib
import secrets
import sqlite3
import sys
import time

TEST_DOMAIN = "@chatshare.invalid"
DAY = 86400


def _guard(email: str) -> None:
    if not email.endswith(TEST_DOMAIN):
        raise SystemExit(f"拒绝：{email} 不是 {TEST_DOMAIN} 的测试邮箱")


def _user(conn, email: str, at: int, password: str = "") -> str:
    """铺一个走查用户。`password` 给了就给他一个真密码。

    默认的 `'!staged'` 是一串**任何口令都验不过**的哈希占位：普通走查用会话进站，
    不需要密码，而留一个空哈希等于留一个「空密码也能登」的账号。但**注销那条路要
    输密码**——它的闸门就是「此刻坐在键盘前的是本人」——所以走查注销必须能给一个
    口令，否则只能验到「密码错了」那一支。
    """
    _guard(email)
    row = conn.execute("SELECT user_id FROM users WHERE email=?", (email,)).fetchone()
    stored = "!staged"
    if password:
        sys.path.insert(0, "/app")
        from carpool import users
        stored = users.hash_password(password)
    if row:
        if password:
            conn.execute("UPDATE users SET password_hash=? WHERE user_id=?",
                         (stored, str(row["user_id"])))
        return str(row["user_id"])
    uid = "u_stage" + secrets.token_hex(6)
    conn.execute("""INSERT INTO users(user_id, email, password_hash, status,
                                      verified_at, created_at)
                    VALUES (?,?,?,'active',?,?)""", (uid, email, stored, at, at))
    return uid


def _ticket(conn, uid: str, account_id: str, seat: str, at: int,
            days: int = 30, seats: int = 3) -> str:
    """给一个人开一张真的（走重算的）票。

    **到期时间不能直接写**：它是从订单流水重算出来的缓存。直接写一个数
    进去，六十秒后后台那轮扫过期就会按重算的结果（0）把它标成 expired——
    第一次验收走查就是这么翻车的：页面上没有「进入聊天」，因为那张票
    在库里已经是「已到期」。
    """
    sys.path.insert(0, "/app")
    from carpool import entitlements
    ent_id = "e_stage" + secrets.token_hex(8)
    order_id = "o_stage" + secrets.token_hex(8)
    offer = f"plus-{seats}-{days}d"
    conn.execute("""INSERT INTO orders(order_id, user_id, offer_id, kind,
                                        entitlement_id, tier, seats, days,
                                        amount_minor, status, provider,
                                        created_at, paid_at)
                    VALUES (?,?,?,'purchase',NULL,'plus',?,?,?,'paid','staged',?,?)""",
                 (order_id, uid, offer, seats, days, 0, at, at))
    conn.execute("""INSERT INTO entitlements(entitlement_id, user_id, tier, seats,
                                             source_order_id, starts_at, ends_at,
                                             retained_until, state, created_at)
                    VALUES (?,?,'plus',?,?,?,0,0,'active',?)""",
                 (ent_id, uid, seats, order_id, at, at))
    conn.execute("UPDATE orders SET entitlement_id=? WHERE order_id=?", (ent_id, order_id))
    conn.execute("""INSERT INTO seat_bindings(entitlement_id, seat, state, reason,
                                              assigned_at, account_id, vehicle)
                    VALUES (?,?,'active','staged',?,?,?)""",
                 (ent_id, seat, at, account_id, seats))
    entitlements._apply_replay(conn, ent_id, at)
    return ent_id


def _session(conn, uid: str, label: str, at: int) -> None:
    out = pathlib.Path("/tmp/walks")
    out.mkdir(exist_ok=True)
    sid = secrets.token_urlsafe(32)
    conn.execute("""INSERT INTO sessions(sid, user_id, user_agent, ip_digest,
                                         created_at, last_seen, expires_at)
                    VALUES (?,?,'stage','stage',?,?,?)""",
                 (sid, uid, at, at, at + 2 * DAY))
    path = out / f"{label}.sid"
    path.write_text(sid)
    path.chmod(0o600)


def stage(conn, mixed: bool = False, password: str = "") -> None:
    """铺三个（或五个）走查用的乘客。

    `mixed=True` 铺的是**判据 7** 要的那个局面：一辆车上同时有 3 人车和 5 人车
    的乘客（车能坐几个取车上最小的车型——所以那辆车坐满 3 个），再来一个人时
    他必须被分到**别的号**上。再加上一辆只有一个乘客的车，用来验「两个号上
    同一个席位号是两个人」。
    """
    at = int(time.time())
    cars = [r["account_id"] for r in conn.execute(
        """SELECT account_id FROM accounts
           WHERE purpose='paid' AND status='active' AND exclusive_user IS NULL
             AND tier='plus'
             AND NOT EXISTS (SELECT 1 FROM seat_bindings b WHERE b.account_id=accounts.account_id
                             AND b.state IN ('active','retained'))
           ORDER BY created_at LIMIT 3""")]
    if len(cars) < (3 if mixed else 2):
        raise SystemExit(f"池子里空着的 plus 号不够（要 {3 if mixed else 2} 辆）")

    if mixed:
        # 一辆车：3 人车 + 5 人车 + 5 人车 → 上限 min(3,5,5) = 3，坐满
        plan = (("mix1", f"walk-mix1{TEST_DOMAIN}", cars[0], "seat-1", 3),
                ("mix2", f"walk-mix2{TEST_DOMAIN}", cars[0], "seat-2", 5),
                ("mix3", f"walk-mix3{TEST_DOMAIN}", cars[0], "seat-3", 5),
                # 第 4 个人：上面那辆满了，他必须落到别的号上
                ("mix4", f"walk-mix4{TEST_DOMAIN}", cars[1], "seat-1", 5),
                # 另一个号上的一个人（同席位号、不同的人）
                ("mix5", f"walk-mix5{TEST_DOMAIN}", cars[2], "seat-1", 5))
    else:
        plan = (("chat1", f"walk-chat1{TEST_DOMAIN}", cars[0], "seat-1", 3),
                ("chat2", f"walk-chat2{TEST_DOMAIN}", cars[0], "seat-2", 3),
                ("chat3", f"walk-chat3{TEST_DOMAIN}", cars[1], "seat-1", 3))

    for label, email, car, seat, seats in plan:
        uid = _user(conn, email, at, password)
        if not conn.execute("SELECT 1 FROM entitlements WHERE user_id=?", (uid,)).fetchone():
            _ticket(conn, uid, car, seat, at, seats=seats)
        _session(conn, uid, label, at)
    if mixed:
        print("铺好了（混车版）：mix1(3 人车)/mix2(5 人车)/mix3(5 人车) 同车，"
              "mix4 与 mix5 各在别的号上（都是各自的 seat-1）。")
    else:
        print("铺好了：chat1/chat2 同一辆车，chat3 在另一辆。会话写在 /tmp/walks/。")


def stage_upgrade(conn) -> None:
    """铺「免费席位」与「拼车升独享」这两个场景。

    `walk-a` 与 `walk-b` 坐**同一辆 3 人车**（seat-1 / seat-2），所以 a 升独享时
    必须走「换到一个空号」那一支——独享只上空号。那一支才有预留、席位迁移与
    「旧对话变只读」，也正是单测判不了的那一段（它依赖真库里的席位状态）。

    `boss` 不在这里铺：他**一张票都没有**，所以概览页上会出现免费席位那道门，
    而那正是这一走查要看的第一个场景。
    """
    at = int(time.time())
    # **不能挑一辆坐着真实乘客的车。** 第一版的条件是「占用 ≤ 1」，于是它挑中了
    # 池子里最早的那辆——而那辆上坐的是**真正付过钱的人**（他的 seat-1），
    # 接着硬写 seat-1/seat-2，撞唯一索引才暴露出来。要是当时没撞上（比如他坐的是
    # seat-2），走查账号就悄悄坐进了真人的车里，而那一支要验的正是「车上有别人」。
    # 所以条件改成：**车上除了走查账号，没有别人**。
    cars = [r["account_id"] for r in conn.execute(
        """SELECT account_id FROM accounts
           WHERE purpose='paid' AND status='active' AND exclusive_user IS NULL
             AND tier='plus'
             AND NOT EXISTS (SELECT 1 FROM seat_bindings b
                               JOIN entitlements e ON e.entitlement_id=b.entitlement_id
                               JOIN users u ON u.user_id=e.user_id
                              WHERE b.account_id=accounts.account_id
                                AND b.state IN ('active','retained')
                                AND u.email NOT LIKE ?)
           ORDER BY created_at LIMIT 1""", (f"%{TEST_DOMAIN}",))]
    if not cars:
        raise SystemExit("池子里没有一辆只坐走查账号的 plus 号")
    # 座位号也**现算**，不写死 seat-1/seat-2：车上可能已经坐着别的走查账号
    # （上一次没收场的），写死就会撞唯一索引。
    taken = {r["seat"] for r in conn.execute(
        "SELECT seat FROM seat_bindings WHERE account_id=?"
        " AND state IN ('active','retained')", (cars[0],))}
    free = [name for name in (f"seat-{i}" for i in range(1, 4)) if name not in taken]
    if len(free) < 2:
        raise SystemExit(f"这辆走查车上只剩 {len(free)} 个位子，先收场再铺")
    plan = (("a", f"walk-a{TEST_DOMAIN}", free[0]),
            ("b", f"walk-b{TEST_DOMAIN}", free[1]))
    for label, email, seat in plan:
        uid = _user(conn, email, at)
        if not conn.execute("SELECT 1 FROM entitlements WHERE user_id=?", (uid,)).fetchone():
            _ticket(conn, uid, cars[0], seat, at, seats=3)
        _session(conn, uid, label, at)
    print("铺好了：walk-a 与 walk-b 同坐一辆 3 人车（升独享要走「换空号」那一支）。")


def stage_free(conn) -> None:
    """给**已经在免费车上**的乘客开一份走查用的会话。

    **不铺票，也不建用户。** 免费席位是产品自己给的（`free.py` 那条路：验证邮箱 →
    分到一辆免费车的座位上），而这里要回答的问题是「免费车上的乘客能不能正常用」——
    铺一张假的 plus 票，问的就变成「我铺的假票能不能用」了。所以这里只做一件事：
    从真实的免费乘客里挑一个，给他在 `sessions` 里开一行（`user_agent='stage'`，
    收场时按这个标记删掉，别的会话一个都不碰）。

    为什么值得单独跑：免费车的号是 `tier='free'`、`purpose='free'`，走的是 **Free
    那一档的策略**——墙比 Plus 窄，少一条路径就会在乘客的页面上留下错误面。而走查
    一直只跑付费车（`stage` 挑的是 `purpose='paid'`）。
    """
    at = int(time.time())
    rows = [dict(r) for r in conn.execute("""
        SELECT e.user_id, u.email, b.account_id, b.seat, a.status AS car_status,
               (SELECT COUNT(*) FROM account_credentials c
                 WHERE c.account_id = a.account_id) AS creds
          FROM entitlements e
          JOIN seat_bindings b ON b.entitlement_id = e.entitlement_id
          JOIN accounts a ON a.account_id = b.account_id
          JOIN users u ON u.user_id = e.user_id
         WHERE a.purpose = 'free' AND b.state IN ('active', 'retained')
         ORDER BY (a.status = 'active') DESC, e.created_at
         LIMIT 1""")]
    if not rows:
        raise SystemExit("池子里没有坐在免费车上的人（e/purpose=free 没有座位）")
    who = rows[0]
    _session(conn, who["user_id"], "free1", at)
    print(f"挑到免费车 {who['account_id'][:8]}（车状态 {who['car_status']}，"
          f"凭据 {who['creds']} 份）上的乘客 {who['email']}，"
          f"会话写在 /tmp/walks/free1.sid。")
    if who["car_status"] != "active":
        print("  ！！这辆车不是 active —— 进门会被挡在「这辆车的号暂时不可用」上，"
              "而那正是这条走查要看的第一个东西。")


def clean(conn) -> None:
    """收场：删掉铺出来的票和会话，**保留用户**（下次铺可以复用同一个账号）。"""
    gone = 0
    for row in conn.execute(
            """SELECT user_id FROM users WHERE email LIKE ?""", (f"%{TEST_DOMAIN}",)):
        uid = str(row["user_id"])
        for ent in conn.execute("SELECT entitlement_id FROM entitlements WHERE user_id=?",
                                (uid,)):
            eid = str(ent["entitlement_id"])
            if conn.execute("SELECT COUNT(*) FROM orders WHERE entitlement_id=?"
                            " AND provider='free'", (eid,)).fetchone()[0]:
                continue                       # 免费席位是真状态，不删
            conn.execute("DELETE FROM orders WHERE entitlement_id=?", (eid,))
            conn.execute("DELETE FROM seat_bindings WHERE entitlement_id=?", (eid,))
            conn.execute("DELETE FROM entitlements WHERE entitlement_id=?", (eid,))
            gone += 1
        conn.execute("DELETE FROM sessions WHERE user_id=? AND user_agent='stage'", (uid,))
    print(f"收掉铺出来的票 {gone} 张，清掉铺出来的会话。")
    left = conn.execute("SELECT COALESCE(SUM(amount_minor),0) FROM orders"
                        " WHERE status='paid' AND refunded_at=0").fetchone()[0]
    print(f"剩下的营业额：{left} 分（真钱那一笔应当还在，且 provider 是渠道名）")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="真机验收的铺场/收场")
    parser.add_argument("action", choices=("stage", "clean"))
    parser.add_argument("--free", action="store_true",
                        help="给一个真实的免费车乘客开一份会话（不铺票、不建用户）")
    parser.add_argument("--upgrade", action="store_true",
                        help="铺免费席位与拼车升独享那两个场景（walk-a / walk-b 同车）")
    parser.add_argument("--mixed", action="store_true",
                        help="铺判据 7 要的混车局面（3 人车 + 5 人车同车，第 4 人在别的号上）")
    parser.add_argument("--password", default="",
                        help="给这次铺的走查用户设一个真密码（只有 @chatshare.invalid 收）")
    parser.add_argument("--db", default="/state/carpool.db")
    args = parser.parse_args(argv)

    conn = sqlite3.connect(args.db, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.isolation_level = None
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("BEGIN")
    conn.execute("PRAGMA defer_foreign_keys=ON")   # 订单和权益互相指着
    if args.action == "stage":
        if args.free:
            stage_free(conn)
        elif args.upgrade:
            stage_upgrade(conn)
        else:
            stage(conn, mixed=args.mixed, password=args.password)
    else:
        clean(conn)
    conn.execute("COMMIT")
    print("外键检查:", conn.execute("PRAGMA foreign_key_check").fetchall() or "干净")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
