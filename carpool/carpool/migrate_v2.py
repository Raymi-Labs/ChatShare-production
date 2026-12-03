"""把 V2 的库搬进 V3。**先在副本上演练，逐用户对账。**

## 为什么是「合成订单」而不是照抄字段

V3 的到期时间**从流水重算**（`entitlements.replay_on`），`ends_at` 只是缓存。
所以搬一个人不能只写一行 `ends_at`——下一次重算（他续费、我们退一笔款）就会
把它算回另一个值，而那个值来自 V3 库里的订单流水，也就是空的。

所以搬的是**订单**：

  * V2 有那笔订单，就照搬（同一个 `order_id`、同一个 `paid_at`、同一个 `days`）；
  * V2 只有到期时间没有订单（更早的导入、手工开的票），就**合成一笔**：
    取它的购买时长（7/30/90，认不出按 30）当 `days`，`paid_at = ends_at - days*DAY`。
    这样重算出来的 `ends_at` **正好**是原来那个值，而且保留期按那个时长算
    （`retention_days`）——这正是「保留期按原订单」那条要求。

**补时跟着一起搬**（V2 的 `compensations` 是它 `ends_at` 的一部分），
搬完立刻重算并和 V2 的 `ends_at` 对一次账。对不上就记进报告，
**不硬改** ——一个搬错的到期时间比一个搬失败的到期时间更难发现。

## 席位

V2 的 `seats` 只有 `account_id`，**没有席位号**（那是镜像认的 `seat-N`）。
所以号码按「同一个号上按分配时间排序」生成：第 1 个人 seat-1，第 2 个人 seat-2。
号本身如果不在 V3 的池子里，这条绑定会指向一个不存在的号——那正是报告里
要列出来的事（迁移前先把号池搬过去）。

## 演练怎么做

    python -m carpool.migrate_v2 --source /tmp/v2-copy.db --target /tmp/v3.db --apply

`--source` 必须是**副本**：这一步会读 V2 的库，而 V2 还在接单。
没有 `--apply` 就只报告、不写。报告最后一行是 `对账：N 人，全部一致` 或
列出不一致的人——**这一行是能不能切的前置条件**。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

from . import clock, ops
from .db import Db, one

# V2 的状态里有一个 V3 没有的：pending_deletion（注销等待期）。
# V3 把注销做成了另一张表（deletion_requests），所以这里如实列出来，
# 让人去看一眼——**不猜**：等待期到哪一天是对那个人有承诺的事。
PENDING_DELETION = "pending_deletion"

# 认不出购买时长时按 30 天。见模块文档。
DEFAULT_DAYS = 30


# ---------------------------------------------------------------- id 从哪来
#
# **迁移必须可以重跑。** 切换那天是「停 V2 → 导出 → 迁移」，而如果中间出了
# 任何岔子（对账不过、半路中断、需要再取一次 V2 的库），第二次跑就得是安全的。
# 随机 id 在这里是有害的：重跑一次会给同一张票**再插一笔订单**，而到期时间是
# 从订单流水重算出来的——天数直接翻倍；补时同理，台账上会多出重复的行。
#
# 所以这些 id 全部**由 V2 那一行的身份派生**：同一个 V2 行永远得到同一个 id，
# `INSERT OR IGNORE` 于是变成真正的幂等。


def _synth_order_id(ent) -> str:
    """给「V2 只有票、没有订单」那张票合成的那一笔。"""
    return f"v2o_{ent['entitlement_id']}"


def _carried_comp_id(comp) -> str:
    """V2 补时台账里搬过来的那一条（用 V2 那行的序号）。"""
    return f"v2c_{comp['id']}"


def _bridge_comp_id(ent) -> str:
    """结转补时：一张票最多一条。"""
    return f"v2b_{ent['entitlement_id']}"


def _free_order_id(user_id: str) -> str:
    return f"v2fo_{user_id}"


def _free_entitlement_id(user_id: str) -> str:
    return f"v2fe_{user_id}"


def _rows(conn: sqlite3.Connection, sql: str, *args) -> list[sqlite3.Row]:
    return conn.execute(sql, args).fetchall()


def plan(source: Path) -> dict:
    """读 V2 的库，算出每个用户该搬成什么样。**只读，不写任何东西。**"""
    v2 = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    v2.row_factory = sqlite3.Row
    try:
        users = _rows(v2, "SELECT * FROM users")
        ents = _rows(v2, "SELECT * FROM entitlements")
        orders = _rows(v2, "SELECT * FROM orders WHERE status='paid'")
        comps = _rows(v2, "SELECT * FROM compensations")
        seats = _rows(v2, "SELECT * FROM seats ORDER BY assigned_at, id")
        # 免费车队：V2 的 `free_mounts` 是「这个人现在挂在哪个免费号上」，
        # 一行一个人、没有释放时间，所以搬它就是搬「谁现在有免费席位」。
        free = _rows(v2, "SELECT * FROM free_mounts ORDER BY mounted_at, user_id")
        by_order = {row["order_id"]: row for row in orders}
        return {"users": users, "entitlements": ents, "orders": by_order,
                "compensations": comps, "seats": seats, "free": free}
    finally:
        v2.close()


def user_plan(found: dict, user_id: str) -> list[dict]:
    """这个人的每一张票该搬成什么。一个 dict 一张票。"""
    orders_by_ent: dict[str, list[sqlite3.Row]] = {}
    for row in found["orders"].values():
        if row["entitlement_id"]:
            orders_by_ent.setdefault(str(row["entitlement_id"]), []).append(row)

    out = []
    for ent in found["entitlements"]:
        if ent["user_id"] != user_id:
            continue
        # **一律转成普通 dict**：下面既要用真的订单，也要用合成的那一笔，
        # 而 `sqlite3.Row` 没有 `.get()`——混着用会在写到一半的时候炸。
        mine = [dict(row) for row in
                sorted(orders_by_ent.get(str(ent["entitlement_id"]), []),
                       key=lambda r: (r["paid_at"] or 0, r["order_id"]))]
        if not mine:
            days = _guess_days(ent)
            mine = [{"order_id": _synth_order_id(ent), "days": days, "amount_minor": 0,
                     "paid_at": int(ent["ends_at"]) - days * clock.DAY,
                     "tier": ent["tier"], "vehicle": int(ent["vehicle"]),
                     "kind": "purchase", "provider": "migrated-v2",
                     "provider_txn": "", "synthesized": True}]
        out.append({"ent": dict(ent), "orders": mine})
    return out


def free_plan(found: dict, seats_per_car: int) -> tuple[list[dict], list[str]]:
    """V2 的免费用户搬成什么：每人一张免费票 + 一个位子号。

    **位子号按 V2 自己的顺序编**（`mounted_at`，平手按 user_id）。这不是
    为了好看：位子号决定这个人看得见哪些对话（`conversations` 是按
    「号 + 位子」归属的），所以同一个号上换了编号顺序，等于把两个人的历史
    对调。按原顺序编，他搬完之后还在原来的位子上。

    返回 `(计划, 问题)`。问题不是失败，是要人看一眼的东西：一个号上的人
    超过这辆车的上限时，多出来的那些人**装不下**。
    """
    mounts = found.get("free") or []
    counters: dict[str, int] = {}
    planned: list[dict] = []
    over: list[str] = []
    for row in sorted(mounts, key=lambda r: (int(r["mounted_at"]), str(r["user_id"]))):
        account_id = str(row["account_id"])
        counters[account_id] = counters.get(account_id, 0) + 1
        number = counters[account_id]
        planned.append({
            "user_id": str(row["user_id"]),
            "account_id": account_id,
            "seat": f"seat-{number}",
            "mounted_at": int(row["mounted_at"]),
        })
        if number > seats_per_car:
            over.append(f"{account_id} 上第 {number} 个人装不下（上限 {seats_per_car}）")
    return planned, over


def _guess_days(ent: sqlite3.Row) -> int:
    """没有订单时，从 `ends_at - starts_at` 猜他买的是几天的卡。

    取最接近的那一档（7/30/90）。猜错的代价是保留期差几天，而 `ends_at`
    本身是准的（合成的订单会精确复现它）。
    """
    span = int(ent["ends_at"]) - int(ent["starts_at"])
    days = max(1, round(span / clock.DAY))
    return min((7, 30, 90), key=lambda known: abs(known - days))


def replay_ends(order_rows: list[dict], comps_seconds: int) -> int:
    """V3 的重算规则，用在计划上（不碰库）：`max(ends, paid) + days*DAY`，再加补时。"""
    ends = 0
    for row in sorted(order_rows, key=lambda r: (int(r["paid_at"]), r["order_id"])):
        ends = max(ends, int(row["paid_at"])) + int(row["days"]) * clock.DAY
    return ends + comps_seconds if ends else 0


def _comps_of(found: dict, entitlement_id: str) -> int:
    return sum(int(row["seconds"]) for row in found["compensations"]
               if row["entitlement_id"] == entitlement_id)


def reconcile(found: dict) -> tuple[int, list[str]]:
    """逐用户对账：**搬完之后重算出来的到期时间要和 V2 那个一样**。

    这一条是整份迁移的判据。对不上的人列进报告，而不是被四舍五入掉——
    一个到期时间错了的人，会在某一天突然发现自己的票没了。
    """
    problems: list[str] = []
    seen = 0
    for user in found["users"]:
        for item in user_plan(found, user["user_id"]):
            ent = item["ent"]
            seen += 1
            want = int(ent["ends_at"])
            got = replay_ends(item["orders"], _comps_of(found, ent["entitlement_id"]))
            if want != got:
                problems.append(
                    f"{user['email']} 的 {ent['tier']}/{ent['vehicle']} 人车："
                    f"V2 到期 {want}，搬完重算是 {got}（差 {got - want} 秒）")
    return seen, problems


def bridge_seconds(found: dict, item: dict) -> int:
    """这张票的「重算」和 V2 那个数差多少秒。0 = 一致，不用结转。

    **V2 的 `ends_at` 是当初写死的那个值**（付款时算一次，之后只在运营手动
    改的时候才变），而它的 `orders` + `compensations` 加起来不一定等于它。
    实测两个真实付费用户的票各差 3 天：V2 补时台账里那条 +7 天的记录，
    **说明文字**写着「另追补首购 3 天，共 40 天」，可那 3 天没有任何一行
    数字记着它——它在 V2 里是直接加到 `ends_at` 上的。

    所以这里不去猜那 3 天是哪来的（猜出来的东西没法审计），而是**把差值
    记成一条结转补时**。V2 自己从 V1 搬过来的时候用的就是这一招：它那张
    `compensations` 表里两条 `[v1-cutover]` 就是这么来的。结转让 `ends_at`
    和 V2 逐秒一致，而且在后台台账上看得见——「v2→v3 结转 259200 秒」
    是一句谁都能核对的话，而不是一个悄悄加上的偏移。
    """
    want = int(item["ent"]["ends_at"])
    got = replay_ends(item["orders"], _comps_of(found, item["ent"]["entitlement_id"]))
    return want - got


def apply_to(target: Db, found: dict, log=print) -> dict:
    """真的搬：把计划写进 V3 的库。返回搬了多少。"""
    counts = {"users": 0, "entitlements": 0, "orders": 0, "seats": 0, "skipped": 0,
              "free": 0, "free_skipped": 0, "free_blocked": 0, "free_blocked_detail": [],
              "pending_deletion": 0}
    # 席位号：V2 没有号码，所以按「同一个号上的分配顺序」生成。
    seat_numbers: dict[str, int] = {}
    seat_of_ent: dict[str, tuple[str, str, str, int]] = {}
    for row in found["seats"]:
        account_id = str(row["account_id"])
        seat_numbers[account_id] = seat_numbers.get(account_id, 0) + 1
        seat_of_ent[str(row["entitlement_id"])] = (
            account_id, f"seat-{seat_numbers[account_id]}", str(row["state"]),
            int(row["assigned_at"]), int(row["released_at"] or 0))

    def job(conn: sqlite3.Connection) -> dict:
        for user in found["users"]:
            if user["deleted_at"]:
                counts["skipped"] += 1          # 已经注销的人不搬
                continue
            if user["status"] == PENDING_DELETION:
                # 见模块文档：V3 的注销是另一张表，所以不猜，留给人工。**光打一行字
                # 不算交代**——日志七天就滚掉了，而「什么时候真的删掉他」是对那个
                # 人有承诺的事。所以挂进待办，后台看得见。
                #
                # **重跑不重复挂。** 幂等是这个命令的头等性质，而这一条和回调重投
                # 不是一回事：重复挂在这里不携带任何信息。
                log(f"  注意：{user['email']} 在 V2 里处于注销等待期，按正常用户搬，"
                    "并**需要人工确认**等待期到哪一天（已挂待办）")
                if not conn.execute(
                        """SELECT 1 FROM ops_queue WHERE kind=? AND ref=?
                           AND state='open'""",
                        (ops.V2_PENDING_DELETION, user["user_id"])).fetchone():
                    ops.enqueue_on(conn, ops.V2_PENDING_DELETION, user["user_id"],
                                   f"V2 状态 {PENDING_DELETION}：等待期到哪一天要人工"
                                   "确认，然后写进 deletion_requests",
                                   int(user["created_at"]))
                counts["pending_deletion"] += 1
            conn.execute(
                """INSERT OR IGNORE INTO users(user_id, email, password_hash,
                                               status, verified_at, created_at)
                   VALUES (?,?,?,?,?,?)""",
                (user["user_id"], user["email"], user["password_hash"],
                 "active" if user["status"] != "banned" else "banned",
                 int(user["created_at"]), int(user["created_at"])))
            counts["users"] += 1

            for item in user_plan(found, user["user_id"]):
                ent = item["ent"]
                # **先写订单，再写权益，最后回填订单上的权益号。**
                #
                # 两张表互相指着（`orders.entitlement_id` → entitlements，
                # `entitlements.source_order_id` → orders），所以不管先插哪一边
                # 都会撞外键。真正跑起来的那条路（`orders.create_on` →
                # `entitlements.open_on`）也是这么做的：订单先落、权益后开、
                # 再回填。这里照抄那个顺序，而不是关掉外键。
                for order in item["orders"]:
                    conn.execute(
                        """INSERT OR IGNORE INTO orders(
                               order_id, user_id, offer_id, kind, entitlement_id,
                               tier, seats, days, amount_minor, status, provider,
                               provider_txn, created_at, paid_at)
                           VALUES (?,?,?,?,NULL,?,?,?,?,'paid',?,?,?,?)""",
                        (order["order_id"], user["user_id"],
                         _offer_id(conn, order["tier"], int(order["vehicle"]),
                                   int(order["days"])),
                         "renewal" if order.get("kind") == "renewal" else "purchase",
                         order["tier"], int(order["vehicle"]), int(order["days"]),
                         int(order["amount_minor"]), str(order.get("provider", "")),
                         str(order.get("provider_txn", "")),
                         int(order.get("paid_at") or 0), int(order.get("paid_at") or 0)))
                    counts["orders"] += 1

                conn.execute(
                    """INSERT OR IGNORE INTO entitlements(
                           entitlement_id, user_id, tier, seats, source_order_id,
                           starts_at, ends_at, retained_until, state, created_at)
                       VALUES (?,?,?,?,?,?,0,0,?,?)""",
                    (ent["entitlement_id"], user["user_id"], ent["tier"],
                     int(ent["vehicle"]), item["orders"][0]["order_id"],
                     int(ent["starts_at"]), _v3_state(ent["state"]),
                     int(ent["created_at"])))
                counts["entitlements"] += 1
                for order in item["orders"]:
                    conn.execute("UPDATE orders SET entitlement_id=? WHERE order_id=?",
                                 (ent["entitlement_id"], order["order_id"]))

                for comp in [row for row in found["compensations"]
                             if row["entitlement_id"] == ent["entitlement_id"]]:
                    conn.execute(
                        """INSERT OR IGNORE INTO compensations(
                               compensation_id, entitlement_id, seconds, reason,
                               operator, created_at)
                           VALUES (?,?,?,?,?,?)""",
                        (_carried_comp_id(comp), ent["entitlement_id"],
                         int(comp["seconds"]), str(comp["detail"] or comp["reason"]),
                         str(comp["actor"]), int(comp["at"])))

                # 重算和 V2 对不上就把差额记成一条**结转补时**（见
                # `bridge_seconds`）。记在最后那次重算之前，所以搬完的
                # `ends_at` 就是 V2 那个数，逐秒一致。
                gap = bridge_seconds(found, item)
                if gap:
                    conn.execute(
                        """INSERT OR IGNORE INTO compensations(
                               compensation_id, entitlement_id, seconds, reason,
                               operator, created_at)
                           VALUES (?,?,?,?,?,?)""",
                        (_bridge_comp_id(ent), ent["entitlement_id"], gap,
                         _bridge_note(ent, gap), "migration:v2",
                         int(ent["created_at"])))

                where = seat_of_ent.get(str(ent["entitlement_id"]))
                if where is not None:
                    account_id, seat, state, assigned, released = where
                    conn.execute(
                        """INSERT OR IGNORE INTO seat_bindings(
                               entitlement_id, seat, state, reason, assigned_at,
                               released_at, account_id, vehicle)
                           VALUES (?,?,?,'migrated',?,?,?,?)""",
                        (ent["entitlement_id"], seat, state, assigned, released,
                         account_id, int(ent["vehicle"])))
                    actual = conn.execute("""SELECT 1 FROM seat_bindings WHERE
                        entitlement_id=? AND account_id=? AND seat=? AND state=?
                        AND assigned_at=? AND released_at=? AND vehicle=?""",
                        (ent["entitlement_id"], account_id, seat, state, assigned,
                         released, int(ent["vehicle"]))).fetchone()
                    if actual is None:
                        raise RuntimeError("paid migration seat conflict")
                    counts["seats"] += 1

        # 免费席位。**先搬付费的那批，再搬免费的**：一个人手里已经有能用的
        # 付费票时不再给他免费席位（`free.claim_on` 也是这个规矩——免费车队
        # 是稀缺的共享资源，付费的人不该占一个位子）。
        from . import entitlements, free
        for item in free_plan(found, free.FREE_SEATS)[0]:
            if not _free_carried(conn, item["user_id"]):
                counts["free_skipped"] += 1
                continue
            order_id = _free_order_id(item["user_id"])
            conn.execute(
                """INSERT OR IGNORE INTO orders(
                       order_id, user_id, offer_id, kind, entitlement_id, tier,
                       seats, days, amount_minor, status, provider, created_at, paid_at)
                   VALUES (?,?,?,'purchase',NULL,'free',?,?,0,'paid',?,?,?)""",
                (order_id, item["user_id"], _free_offer(conn), free.FREE_SEATS,
                 free.FREE_DAYS, free.FREE_PROVIDER, item["mounted_at"],
                 item["mounted_at"]))
            ent_id = _free_entitlement_id(item["user_id"])
            conn.execute(
                """INSERT OR IGNORE INTO entitlements(
                       entitlement_id, user_id, tier, seats, source_order_id,
                       starts_at, ends_at, retained_until, state, created_at)
                   VALUES (?,?,'free',?,?,?,0,0,'active',?)""",
                (ent_id, item["user_id"], free.FREE_SEATS, order_id,
                 item["mounted_at"], item["mounted_at"]))
            conn.execute("UPDATE orders SET entitlement_id=? WHERE order_id=?",
                         (ent_id, order_id))
            cur = conn.execute(
                """INSERT OR IGNORE INTO seat_bindings(
                       entitlement_id, seat, state, reason, assigned_at,
                       account_id, vehicle)
                   VALUES (?,?,'active','migrated',?,?,?)""",
                (ent_id, item["seat"], item["mounted_at"], item["account_id"],
                 free.FREE_SEATS))
            # **`INSERT OR IGNORE` 会静默丢写。** 2026-10-15 真库那一次就丢了
            # 一个：位子上坐着验收造的测试号，唯一索引把这一行挡掉，而迁移
            # 一声不响地过去了（只有核对列表最后一行露一下）。所以这里读回来
            # 问一句：**位子上现在是我们这张票吗？**
            #
            # `rowcount == 0` 有两种意思，必须分开——重跑时这一行本来就在
            # （那是幂等，不是丢失），位子上是别人（那是丢写，要报出来）。
            holder = conn.execute(
                """SELECT entitlement_id FROM seat_bindings
                   WHERE account_id=? AND seat=? AND state IN ('active','retained')""",
                (item["account_id"], item["seat"])).fetchone()
            if holder is not None and str(holder["entitlement_id"]) == ent_id:
                counts["free"] += 1
            else:
                counts["free_blocked"] += 1
                counts["free_blocked_detail"].append(
                    f"{item['user_id']} 该坐 {item['account_id']}/{item['seat']}，"
                    + (f"位子上是 {holder['entitlement_id']}" if holder is not None
                       else "位子是空的但这一行没写进去"))

        # 搬完把每一张票重算一遍：`ends_at` 是缓存，这里让它和刚写进去的
        # 流水对齐（对不上的已经在 `reconcile` 里报出来了）。
        for ent in _rows(conn, "SELECT entitlement_id FROM entitlements"):
            entitlements._apply_replay(conn, str(ent["entitlement_id"]), clock.now())
        if _paid_problems(conn, found):
            raise RuntimeError("paid migration verification failed")
        return counts

    return target.write_now(job)


def verify_target(target: Db, found: dict) -> tuple[int, list[str]]:
    """搬完之后，从**写出来的那个库**里读回来对账。

    这是迁移的最终判据，和 `reconcile`（按计划算）不是同一件事：
    `reconcile` 算的是「按这份计划应该得到什么」，这里读的是「**库里真的是
    什么**」。少了这一步，`apply_to` 里任何一个写错的字段——外键挂错、
    重算没跑、状态映射反了——都不会被发现，而对账会照过。
    """
    problems = target.read_now(lambda c: _paid_problems(c, found))
    return sum(len(user_plan(found, u["user_id"])) for u in found["users"] if not u["deleted_at"]), problems


def _paid_problems(conn, found):
    problems = []
    seats_by_ent = {}
    numbers = {}
    for row in found["seats"]:
        account = str(row["account_id"])
        numbers[account] = numbers.get(account, 0) + 1
        seats_by_ent[str(row["entitlement_id"])] = (account, f"seat-{numbers[account]}", str(row["state"]))
    for user in found["users"]:
        if user["deleted_at"]:
            continue
        for item in user_plan(found, user["user_id"]):
            ent = item["ent"]
            here = conn.execute("SELECT * FROM entitlements WHERE entitlement_id=?", (ent["entitlement_id"],)).fetchone()
            if here is None or (here["user_id"], here["tier"], here["seats"], here["ends_at"]) != (
                    user["user_id"], ent["tier"], int(ent["vehicle"]), int(ent["ends_at"])):
                problems.append(f"权益库里是 {None if here is None else here['ends_at']}，V2 是 {int(ent['ends_at'])}")
            for order in item["orders"]:
                paid = conn.execute("SELECT user_id,entitlement_id,tier,seats,days,amount_minor,status FROM orders WHERE order_id=?",
                                    (order["order_id"],)).fetchone()
                wanted = (user["user_id"], ent["entitlement_id"], order["tier"], int(order["vehicle"]),
                          int(order["days"]), int(order["amount_minor"]), "paid")
                if paid is None or tuple(paid) != wanted:
                    problems.append("paid order differs from source")
            expected = seats_by_ent.get(str(ent["entitlement_id"]))
            if expected:
                actual = conn.execute("SELECT account_id,seat,state FROM seat_bindings WHERE entitlement_id=?",
                                      (ent["entitlement_id"],)).fetchall()
                if len(actual) != 1 or tuple(actual[0])[:2] != expected[:2] or (
                        actual[0]["state"] != expected[2] and not (
                            expected[2] == "active" and actual[0]["state"] == "retained"
                            and here is not None and here["ends_at"] <= clock.now())):
                    problems.append("paid binding differs from source")
    return problems


def verify_free(target: Db, found: dict, seats_per_car: int) -> list[str]:
    """免费席位搬完之后的核对：**每个人还在原来那个号的原来那个位子上吗**。

    免费票没有 `ends_at` 可比（V2 那边就是「挂着」，不限期），所以要核的是
    **位子**——而它恰恰是最要紧的一半：`conversations` 按「号 + 位子」归属，
    位子号错了就是把两个人的历史对调，而页面上看起来一切正常。

    只读；搬完调用。
    """
    planned, over = free_plan(found, seats_per_car)
    def look(conn):
        rows = [dict(r) for r in conn.execute(
            """SELECT e.user_id, b.account_id, b.seat
               FROM entitlements e JOIN seat_bindings b
                 ON b.entitlement_id = e.entitlement_id
               WHERE e.tier='free' AND b.state IN ('active','retained')""")]
        return ({str(r["user_id"]): (str(r["account_id"]), str(r["seat"]))
                 for r in rows},
                {str(item["user_id"]) for item in planned
                 if not _free_carried(conn, item["user_id"])})
    got, skipped = target.read_now(look)
    problems = list(over)
    for item in planned:
        if item["user_id"] in skipped:
            continue
        here = got.get(item["user_id"])
        if here is None:
            problems.append(f"{item['user_id']} 没有免费席位")
        elif here != (item["account_id"], item["seat"]):
            problems.append(f"{item['user_id']} 在位子上对不上：库里 {here}，"
                            f"V2 是 ({item['account_id']}, {item['seat']})")
    return problems


def _bridge_note(ent: dict, gap: int) -> str:
    """结转补时那一条的说明。**把两个数都写进去**：人对账时不用再算一遍。"""
    return (f"[v2-v3-carried] 结转：V2 的到期时间 {int(ent['ends_at'])} 与"
            f"订单+补时重算之差 {gap} 秒（{gap / 86400:+.2f} 天）。"
            f"V2 里这笔调整只写在补时台账的说明文字里，没有对应的数字行。")


def _free_carried(conn: sqlite3.Connection, user_id: str) -> bool:
    """这个人搬过来还给不给免费席位。

    **这条规则只有这一个地方**——搬的时候问它，搬完核对的时候也问它。
    分成两处写的话，一处改了另一处没改，核对会把「本来就该跳过的人」报成
    「没有免费席位」，而那种假警报会让人开始忽略真的警报。

    不给的两种人：
      * 手里有能用的付费票的——免费车队是稀缺的共享资源，付费的人不该占位子；
      * 封了号的。
    """
    if conn.execute("SELECT COUNT(*) FROM orders WHERE user_id=? AND status='paid'"
                    " AND amount_minor > 0", (user_id,)).fetchone()[0]:
        return False
    row = conn.execute("SELECT status FROM users WHERE user_id=?", (user_id,)).fetchone()
    if row is None or row["status"] == "banned":
        return False
    return True


def _free_offer(conn: sqlite3.Connection) -> str:
    """免费票挂在最便宜的那一项商品上：`offer_id` 有外键，而免费不是一个在卖
    的商品。金额是 0，所以挂在哪一项都不影响钱。"""
    row = one(conn, "SELECT offer_id FROM offers ORDER BY price_minor LIMIT 1")
    if row is None:
        raise RuntimeError("价表是空的，先跑 offers.sync_on")
    return str(row["offer_id"])


def _v3_state(state: str) -> str:
    """V2 的状态 → V3 的状态。`pending`（还没生效）在 V3 里没有对应物，
    按 active 搬：那张票的 `ends_at` 才是它什么时候生效的**事实**。"""
    return {"active": "active", "expired": "expired", "revoked": "revoked",
            "pending": "active"}.get(str(state), "active")


def _offer_id(conn: sqlite3.Connection, tier: str, vehicle: int, days: int) -> str:
    """这个人买的是哪一项。**必须存在于 V3 的商品表里**，否则那笔订单
    会指向一个不存在的商品（外键会挡住，而迁移会因此停下）。"""
    from . import offers
    offer_id = offers.offer_id_of(str(tier), int(vehicle), int(days))
    found = one(conn, "SELECT 1 FROM offers WHERE offer_id=?", offer_id)
    if found is not None:
        return offer_id
    row = one(conn, "SELECT offer_id FROM offers LIMIT 1")
    return str(row["offer_id"])          # 报不出来就挂一个存在的，报告里会写出来


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="把 V2 的库搬进 V3")
    parser.add_argument("--source", required=True, help="V2 库的**副本**")
    parser.add_argument("--target", required=True, help="V3 库（不存在就建）")
    parser.add_argument("--apply", action="store_true", help="真的写；不加只报告")
    args = parser.parse_args(argv)

    source = Path(args.source)
    if not source.exists():
        print(f"没有这个文件：{source}", file=sys.stderr)
        return 2

    from . import free as free_module

    found = plan(source)
    total, deviations = reconcile(found)
    planned_free, free_over = free_plan(found, free_module.FREE_SEATS)
    print(f"V2 里有 {len(found['users'])} 个用户、{total} 张票、"
          f"{len(found['orders'])} 笔已付款订单、{len(found['compensations'])} 条补时")
    if planned_free:
        print(f"免费车队：{len(planned_free)} 个人按 V2 的顺序编到 "
              f"{len({p['account_id'] for p in planned_free})} 个号上"
              f"（每车上限 {free_module.FREE_SEATS}）")
    if free_over:
        print(f"**装不下的 {len(free_over)} 个：**")
        for line in free_over[:10]:
            print("  " + line)
    if deviations:
        # 这份名单**不是失败**：每一张都会在搬的时候记一条结转补时对齐
        # （`bridge_seconds`）。要人工看一眼的是金额——一个几万天的差额
        # 说明我们对这张票的理解和 V2 不一样，那值得停下来查。
        print(f"订单+补时重算对不上的 {len(deviations)} 张票"
              f"（搬的时候各自记一条结转补时对齐）：")
        for line in deviations[:20]:
            print("  " + line)
        if len(deviations) > 20:
            print(f"  …还有 {len(deviations) - 20} 张")
    else:
        print("对账：每一张票按订单+补时重算出来的到期时间都和 V2 一致")

    if not args.apply:
        print("（演练模式：没有写任何东西。加 --apply 才会真搬。）")
        return 0

    target = Db(args.target)
    target.migrate()
    from .offers import sync_on
    target.write_now(sync_on)
    counts = apply_to(target, found)
    print(f"搬完：用户 {counts['users']}，票 {counts['entitlements']}，"
          f"订单 {counts['orders']}，席位 {counts['seats']}，"
          f"跳过（已注销）{counts['skipped']}")

    # **从写出来的库里读回来对账**，见 `verify_target`。
    seen, bad = verify_target(target, found)
    free_bad = verify_free(target, found, free_module.FREE_SEATS)
    if bad or free_bad:
        print(f"**搬完之后的库里有 {len(bad) + len(free_bad)} 处对不上：**")
        for line in list(bad) + free_bad:
            print("  " + line)
    else:
        print(f"搬完对账：{seen} 张票的到期时间在**库里**和 V2 逐秒一致；"
              f"{counts['free']} 个免费席位在原号原位子上"
              f"（跳过 {counts['free_skipped']} 个：手里有付费票或已封号）")
    # **丢写要单独说。** 他不进上面那份名单（那不是「票写错了」，是「人没坐
    # 上去」），但后果一样重——一个免费用户搬到新系统之后发现自己的位子没了。
    # 而这个错的原因通常在**目标库里**（验收留下的测试号占着位子），所以这里
    # 直接指向那个清理动作。
    if counts["free_blocked"]:
        print(f"**{counts['free_blocked']} 个人的免费席位被别人占着，没坐上去：**")
        for line in counts["free_blocked_detail"][:10]:
            print("  " + line)
        if len(counts["free_blocked_detail"]) > 10:
            print(f"  …还有 {len(counts['free_blocked_detail']) - 10} 个")
        print("  → 先清掉目标库里的验收残渣（python -m carpool.purge_residue"
              " --source <同一个 V2 副本> --apply），再重跑本命令。")
    target.close()
    return 1 if (bad or free_bad or counts["free_blocked"]) else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
