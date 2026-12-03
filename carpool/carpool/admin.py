"""管理员能做的事。**每一个动作都是一次写事务加一行审计。**

## 为什么这些不是几个单独的函数调用

补时 = 写补偿流水 + 重算到期时间；换号 = 放旧座 + 占新座 + 把旧号上的对话标成
只读；退款已经在 `orders.refund_on` 里做成一个事务了。拆开做的话，中间失败会留下
一个说不清的状态（钱退了、座还占着；座换了、旧内容没清），而那是要人去猜的。

所以这里的每个函数都假定自己在一个写事务里，并且**把该做的全做完**。

## 谁做的，只能在这里知道

`actor` 是登录者的邮箱。调用点是路由，而路由是从会话里拿到这个人的——
补偿/换号/退款这些动作在数据里看不出是谁干的，所以审计是唯一能回答
「这笔补时是谁给的」的地方。

## 补时是流水，不是改字段

到期时间永远从流水重算（`entitlements.replay_on`），所以补时必须**写进
`compensations`**，而不是直接加在 `ends_at` 上。加在字段上的话，下一次重算
（用户续费、退款、后台任务）就把它抹掉了——而用户已经在客服那里得到过承诺。
这也正是那两张表在设计时就分开的理由（见迁移 0002 的注释）。
"""

from __future__ import annotations

import json
import sqlite3

from . import (
    accounts,
    allocate,
    audit,
    clock,
    entitlements,
    identity,
    ids,
    ops,
    orders,
    seats,
    sessions,
    slots,
)
from .db import one, queue_audit

# 后台一次能列多少行。多到这个数就该用搜索了。
PAGE = 50


# 「按乘客授权」的三个函数（`is_admin_on` / `grant_on` / `revoke_on`）在
# 2026-10-17 删掉了。后台权限改成独立的 `admins` 表（见 `admins.py`），
# 一个乘客不再可能通过一个标记拿到后台——那正是独立登录要解决的问题。
# `users.is_admin` 这一列留在库里（存量数据、备份格式不动），但它不再是
# 任何一条路的通行证。


def overview_on(conn: sqlite3.Connection, at: int) -> dict:
    """总览。**都是「现在要不要人看」的数字**，不是流水账。

    每一行都要能被追问「那我去看哪一页」，答不出来的数字不该放在这里。
    """
    def count(sql: str, *args) -> int:
        row = conn.execute(sql, args).fetchone()
        return int(row["n"]) if row is not None else 0

    return {
        "ops_open": count("SELECT COUNT(*) AS n FROM ops_queue WHERE state='open'"),
        "orders_today": count(
            "SELECT COUNT(*) AS n FROM orders WHERE created_at >= ?", at - clock.DAY),
        "paid_today": count(
            """SELECT COUNT(*) AS n FROM orders
               WHERE status='paid' AND paid_at >= ?""", at - clock.DAY),
        "revenue_today": count(
            """SELECT COALESCE(SUM(amount_minor),0) AS n FROM orders
               WHERE status='paid' AND refunded_at=0 AND paid_at >= ?""",
            at - clock.DAY),
        "users": count("SELECT COUNT(*) AS n FROM users WHERE deleted_at=0"),
        "accounts_active": count(
            "SELECT COUNT(*) AS n FROM accounts WHERE status='active'"),
        "accounts_paused": count(
            "SELECT COUNT(*) AS n FROM accounts WHERE status<>'active'"),
        "expiring_soon": count(
            """SELECT COUNT(*) AS n FROM entitlements
               WHERE state='active' AND ends_at BETWEEN ? AND ?""",
            at, at + 3 * clock.DAY),
        "seats_held": count(
            """SELECT COUNT(*) AS n FROM seat_bindings
               WHERE state IN ('active','retained')"""),
    }


def search_users_on(conn: sqlite3.Connection, q: str = "",
                    limit: int = PAGE) -> list[sqlite3.Row]:
    """按邮箱或 user_id 搜。空查询就是最近的若干个。

    `LIKE` 里的 `%` 由调用方决定要不要加——这里只做「包含」匹配，
    并把 `%` 和 `_` 转义掉，否则用户输入的一个 `%` 会列出全库。
    """
    if not q:
        return conn.execute(
            """SELECT * FROM users WHERE deleted_at=0
               ORDER BY created_at DESC LIMIT ?""", (limit,),
        ).fetchall()
    needle = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    return conn.execute(
        """SELECT * FROM users WHERE deleted_at=0
             AND (email LIKE ? ESCAPE '\\' OR user_id LIKE ? ESCAPE '\\')
           ORDER BY created_at DESC LIMIT ?""",
        (needle, needle, limit),
    ).fetchall()


def user_detail_on(conn: sqlite3.Connection, user_id: str) -> dict:
    """一个人身上该看的东西，一次查完。

    这是后台最常打开的页面（客服报障的第一句就是「我这个邮箱」），
    所以它一次把所有相关的都拿出来：权益、席位（哪个号上的）、订单、
    补时、待办。
    """
    return {
        "entitlements": entitlements.of_user_on(conn, user_id),
        "seats": {str(ent.entitlement_id): seats.seat_on(conn, ent.entitlement_id)
                  for ent in entitlements.of_user_on(conn, user_id)},
        "orders": orders.of_user_on(conn, user_id),
        "compensations": conn.execute(
            """SELECT c.* FROM compensations c
               JOIN entitlements e ON e.entitlement_id = c.entitlement_id
               WHERE e.user_id=? ORDER BY c.created_at DESC LIMIT ?""",
            (user_id, PAGE),
        ).fetchall(),
        "audit": audit.for_target_on(conn, user_id),
    }


def search_orders_on(conn: sqlite3.Connection, q: str = "", status: str = "",
                     limit: int = PAGE) -> list[orders.Order]:
    """按订单号 / 渠道流水号 / 用户邮箱搜，可只看某个状态。

    客服手里的线索只有订单号；而查「这笔钱到哪去了」时要按渠道流水号查——
    用户报的是支付宝账单里那串数。
    """
    where, args = [], []
    if status:
        where.append("o.status=?")
        args.append(status)
    if q:
        needle = "%" + q.replace("%", "\\%").replace("_", "\\_") + "%"
        where.append("(o.order_id LIKE ? ESCAPE '\\' OR o.provider_txn LIKE ? ESCAPE '\\'"
                     " OR u.email LIKE ? ESCAPE '\\')")
        args += [needle, needle, needle]
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    rows = conn.execute(
        f"""SELECT o.* FROM orders o JOIN users u ON u.user_id = o.user_id
            {clause} ORDER BY o.created_at DESC LIMIT ?""",
        (*args, limit),
    ).fetchall()
    return [orders._row_to(row) for row in rows]


# ---------------------------------------------------------------- 补时


def compensate_on(conn: sqlite3.Connection, entitlement_id: str, seconds: int,
                  reason: str, actor: str, at: int | None = None) -> None:
    """补时。**加的是流水，然后重算。**

    负数也允许（补偿给多了要能改回来），但**理由必须有**：台账要能回答
    「为什么这个人多了三天」。所以空理由直接拒绝。
    """
    if not reason.strip():
        raise ValueError("补时必须写理由")
    at = clock.now() if at is None else at
    conn.execute(
        """INSERT INTO compensations(compensation_id, entitlement_id, seconds,
                                     reason, operator, created_at)
           VALUES (?,?,?,?,?,?)""",
        (ids.compensation(), entitlement_id, int(seconds), reason.strip()[:200],
         actor[:120], at),
    )
    ent = entitlements._apply_replay(conn, entitlement_id, at)
    if ent.usable(at):
        if seats.seat_on(conn, entitlement_id) is None:
            from . import allocate
            allocate.assign_on(conn, entitlement_id, ent.tier, ent.seats,
                               exclusive=ent.seats == 1, at=at)
        else:
            seats.revive_on(conn, entitlement_id)
    audit.record_on(conn, actor, audit.COMPENSATE, entitlement_id,
                    f"{int(seconds)} 秒：{reason.strip()[:60]}", at)


# ---------------------------------------------------------------- 换号


def move_account_on(conn: sqlite3.Connection, entitlement_id: str, account_id: str,
                    actor: str, at: int | None = None) -> seats.Seat | None:
    """把一个人挪到另一个号上。返回**旧席位**（调用方要通知镜像忘掉它）。

    四件事，缺一不可：

      1. 放掉旧席位（否则两个号上都留着一个活跃绑定，而位子只能有一个主人）；
      2. 在指定的号上占一个新席位（`assign_on` 会检查那个号坐得下）；
      3. 把**旧号上**这个人那些对话标成只读——他换号之后不该还能往里发消息；
      4. **把要去的那个号上**他自己的对话标回可写——第 3 条的镜像动作。
         没有这一条的话，换过去再换回来（管理员手动做得到）会留下一批
         「其实坐在这辆车上、却标着只读」的记录，而只读页是按**绑定**判新旧、
         `mode` 那一列只是给后台看的——两个地方就对同一件事给出了不同的答案。
      5. 记一行审计。

    第 3/4 条改的是业务库里的那份记录；镜像侧的内容清理靠调用方拿到旧席位之后
    发的那条通知（`mirror.released`）。**两件都要**：只标只读，下一个人买进
    那个号还是能看到内容；只清内容，旧对话在列表里还是可写的。
    """
    at = clock.now() if at is None else at
    ent = entitlements.get_on(conn, entitlement_id)
    old = seats.release_on(conn, entitlement_id, at=at)
    if old is not None:
        conn.execute(
            """UPDATE conversations SET mode='readonly'
               WHERE account_id=? AND seat=? AND user_id=?""",
            (old.account_id, old.seat, ent.user_id),
        )
    # 第 4 条：要去的那个号上，他自己的对话重新可写。换回来的时候这件事必须发生，
    # 否则「模式」和「他现在坐在哪」会长期不一致。
    conn.execute(
        """UPDATE conversations SET mode='writable'
           WHERE account_id=? AND user_id=?""",
        (account_id, ent.user_id),
    )
    allocate_onto(conn, ent, account_id, at)
    audit.record_on(conn, actor, audit.MOVE_ACCOUNT, entitlement_id,
                    f"{old.account_id + '/' + old.seat if old else '无席位'} → {account_id}",
                    at)
    return old


def allocate_onto(conn: sqlite3.Connection, ent: entitlements.Entitlement,
                  account_id: str, at: int) -> str:
    """在**指定**的号上占一个席位，返回席位号。

    和 `allocate.assign_on` 的区别只有一点：调用方已经挑好了号（运营看得到
    哪个号还有空、哪个号该腾出来），所以这里不重新挑，只在这个号上找空位。

    **撞号由唯一索引 `uniq_seat_held` 拦下**，不在这里先查一遍——两个人坐在
    同一个席位上就是互相看得见对方的对话，这件事必须不可能发生，
    而「先查再写」在并发下是会漏的。
    """
    from . import allocate
    seat = allocate.next_seat_on(conn, account_id, ent.seats)
    conn.execute(
        """INSERT INTO seat_bindings(entitlement_id, seat, state, reason,
                                     assigned_at, account_id, vehicle)
           VALUES (?,?,?,'move',?,?,?)""",
        (ent.entitlement_id, seat, "active", at, account_id, ent.seats),
    )
    return seat


# ---------------------------------------------------------------- 号与商品


def set_account_state_on(conn: sqlite3.Connection, account_id: str, state: str,
                         actor: str, at: int | None = None) -> None:
    """在用 / 停用 / 下线。

    **停用立刻生效，不需要重启**：镜像每次取凭据都重新问一次
    （`accounts.credentials_for_on` 只答 active 的号），所以这个号上的乘客
    在 TTL 内被拒。
    """
    if state not in ("active", "paused", "off"):
        raise ValueError(state)
    conn.execute("UPDATE accounts SET status=? WHERE account_id=?", (state, account_id))
    audit.record_on(conn, actor, audit.ACCOUNT_STATE, account_id, state, at)
    queue_audit(conn, actor='admin:' + str(actor), action='admin.action', object_type='account', object_id=account_id,
                detail={'op': 'account.state', 'state': state}, at=at)


def set_offer_on(conn: sqlite3.Connection, offer_id: str, actor: str,
                 price_minor: int | None = None, listed: bool | None = None,
                 at: int | None = None) -> None:
    """改价 / 上下架。两个都可以单独改。"""
    if price_minor is not None:
        if price_minor <= 0:
            raise ValueError("价格必须大于零")
        conn.execute("UPDATE offers SET price_minor=? WHERE offer_id=?",
                     (int(price_minor), offer_id))
        audit.record_on(conn, actor, audit.OFFER_PRICE, offer_id, str(price_minor), at)
    if listed is not None:
        conn.execute("UPDATE offers SET listed=? WHERE offer_id=?",
                     (1 if listed else 0, offer_id))
        audit.record_on(conn, actor, audit.OFFER_LISTED, offer_id,
                        "上架" if listed else "下架", at)


def offers_on(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM offers ORDER BY tier, seats, days").fetchall()


def set_account_egress_on(conn: sqlite3.Connection, account_id: str,
                          egress_id: str, actor: str, at: int | None = None) -> None:
    """改这个号从哪出去。

    **同一个号的所有用户必须走同一个出口**（PRD 08）：一个账号在几分钟内从
    多个国家登录，是封号信号里最明显的那种。所以出口是号上的属性，
    不是请求上的属性——换出口会立刻影响这个号上的所有人，这就是它该有的样子。
    """
    conn.execute("UPDATE accounts SET egress_id=? WHERE account_id=?",
                 (egress_id or None, account_id))
    # **镜像按 (account_id, 凭据版本) 缓存 Worker。** 只改出口而不动版本，
    # 它会在最多 5 分钟里继续用旧代理，而页面上看起来「改好了」——运营不会
    # 去等，他会以为这个功能坏了。所以复制一版凭据（值不变、版本 +1）当作
    # 重建信号。槽位的 `serving_revision` 落地后，这个信号会换成它。
    cred = one(conn, """SELECT * FROM account_credentials WHERE account_id=?
                        ORDER BY version DESC LIMIT 1""", account_id)
    if cred is not None:
        accounts.put_credentials_on(
            conn, account_id,
            session_token=cred["session_token"], access_token=cred["access_token"],
            jar=json.loads(cred["jar"] or "{}"), user_agent=cred["user_agent"],
            originator=cred["originator"], at=at)
    audit.record_on(conn, actor, audit.ACCOUNT_STATE, account_id,
                    f"出口 → {egress_id or '直连'}", at)


def pool_rows_on(conn: sqlite3.Connection) -> list[dict]:
    """号池一页要的全部：号本身 + 三个能自己算出来的数字。

    `occupants` 和 `holds` 是**两个数**，分开显示：

      * `occupants` —— 真正坐着的人（席位绑定，含保留期）。运营看到的「已坐」。
      * `holds` —— 待支付订单占着的位子。还没付款，所以不算「坐」；
        但**分座时必须算**（`allocate._occupied_rows` 那边算了），
        否则两次下单会把同一个位子卖两次，而第二个人付款时才会发现。

    两个数合起来才是「这辆车现在还有人要」。所以这一页两个都要显示。
    """
    rows = conn.execute("SELECT * FROM accounts ORDER BY created_at DESC").fetchall()
    out = []
    for row in rows:
        account_id = str(row["account_id"])
        cred = one(conn, """SELECT version, created_at FROM account_credentials
                            WHERE account_id=? ORDER BY version DESC LIMIT 1""",
                   account_id)
        hold = one(conn, """SELECT COUNT(*) AS n FROM orders
                            WHERE status='pending' AND hold_account_id=?
                              AND hold_seat <> ''""", account_id)
        out.append({
            "account": row,
            "occupants": seats.bound_seats_on(conn, account_id),
            "cap": allocate.seat_cap_on(conn, account_id) or 0,
            "holds": int(hold["n"]) if hold is not None else 0,
            "cred_version": int(cred["version"]) if cred is not None else 0,
            "cred_at": int(cred["created_at"]) if cred is not None else 0,
            # 最近的槽位作业：后台点完「导出会话」之后，运营要能看见它跑没跑、
            # 失败在什么上——而不是只有一个按钮和一片沉默。
            "jobs": slots.jobs_on(conn, account_id),
            # 客户端档案（一个号对外的那台固定机器）。没有就是「未生成」。
            "client": identity.from_row(row),
        })
    return out


def egress_rows_on(conn: sqlite3.Connection) -> list[dict]:
    """出口 + 它挂了几个号。挂满的出口不该再被选中，所以那个数字要在眼前。"""
    rows = conn.execute("SELECT * FROM egress ORDER BY created_at DESC").fetchall()
    return [{
        "egress": row,
        "used": int(one(conn, "SELECT COUNT(*) AS n FROM accounts WHERE egress_id=?",
                        row["egress_id"])["n"]),
    } for row in rows]


def add_egress_on(conn: sqlite3.Connection, url: str, label: str, max_accounts: int,
                  actor: str, at: int | None = None) -> str:
    """加一个出口。`egress_id` 自己生成——运营手上没有它的名字。"""
    egress_id = "g_" + ids.compensation()[2:]
    at = clock.now() if at is None else at
    conn.execute(
        """INSERT INTO egress(egress_id, url, label, max_accounts, state, created_at)
           VALUES (?,?,?,?, 'active', ?)""",
        (egress_id, url.strip(), label.strip()[:80], max(1, int(max_accounts)), at),
    )
    audit.record_on(conn, actor, audit.ACCOUNT_STATE, egress_id, "新建出口", at)
    return egress_id


def egress_for_url_on(conn: sqlite3.Connection, url: str, actor: str,
                      at: int | None = None) -> str:
    """按 URL 找出口；没有就建一个。空串 = 直连，返回空串。

    号池的配置卡让运营直接贴代理链接，而不是先记住一个 `g_xxx` 的名字。
    同一个链接被多个号使用时**共用一条出口**——那正是「同一家的代理」的意思，
    而 `max_accounts` 会挡着不让它无限挂。
    """
    url = url.strip()
    if not url:
        return ""
    row = one(conn, "SELECT egress_id FROM egress WHERE url=?", url)
    if row is not None:
        return row["egress_id"]
    return add_egress_on(conn, url, "后台新建", 3, actor, at)


def set_egress_state_on(conn: sqlite3.Connection, egress_id: str, state: str,
                        actor: str, at: int | None = None) -> None:
    if state not in ("active", "paused", "off"):
        raise ValueError(state)
    conn.execute("UPDATE egress SET state=? WHERE egress_id=?", (state, egress_id))
    conn.execute("UPDATE accounts SET serving_revision=serving_revision+1 WHERE egress_id=?", (egress_id,))
    audit.record_on(conn, actor, audit.ACCOUNT_STATE, egress_id, f"出口 {state}", at)


def set_egress_geo_on(conn: sqlite3.Connection, egress_id: str, exit_ip: str,
                      timezone: str, actor: str,
                      at: int | None = None) -> None:
    """人工修正出口的 IP/时区（建档时的那次探测可以在这里被纠正）。

    身份锚点固化之后**不会自动变**；这里改的是配置，所以下一次为该出口下的号
    建档时会用新值，已有档案不动（要改已有档案是另一个显式动作）。
    """
    at = clock.now() if at is None else at
    conn.execute(
        "UPDATE egress SET exit_ip=?, timezone=?, probed_at=? WHERE egress_id=?",
        (exit_ip.strip()[:64], timezone.strip()[:64], at, egress_id))
    audit.record_on(conn, actor, audit.ACCOUNT_STATE, egress_id,
                    f"出口地理 {exit_ip or '-'} / {timezone or '-'}", at)


# ---------------------------------------------------------------- 用户与订单


def ban_on(conn: sqlite3.Connection, user_id: str, actor: str, banned: bool,
           at: int | None = None) -> None:
    """封 / 解封。**封号顺手吊销全部会话**——不吊销的话，他手里那个已经
    打开的页面还能继续用到会话过期，而那是 30 天。"""
    at = clock.now() if at is None else at
    conn.execute("UPDATE users SET status=? WHERE user_id=?",
                 ("banned" if banned else "active", user_id))
    if banned:
        sessions.revoke_all_on(conn, user_id, at, "banned")
    audit.record_on(conn, actor, audit.BAN_USER if banned else audit.UNBAN_USER,
                    user_id, "", at)


def mark_paid_on(conn: sqlite3.Connection, order_id: str, actor: str,
                 at: int | None = None) -> orders.Order:
    """补单：**已经确认钱到了**，但回调没到（或者关单之后才到而当时没位子）。

    流水号自己造一个 `manual-<时间>-<操作者>`：它必须唯一（`uniq_orders_txn`
    是幂等的依据），而且**一眼看得出这不是渠道给的**——对账时那一列里出现
    `manual-` 就是人工介入过的痕迹。

    钱的核实走渠道后台，那是人的判断，所以这里只做「记录 + 开通」。
    """
    at = clock.now() if at is None else at
    order = orders.get_on(conn, order_id)
    paid = orders.pay_on(conn, order_id, f"manual:{order_id}",
                         order.amount_minor, at, provider="manual")
    audit.record_on(conn, actor, audit.MARK_PAID, order_id,
                    f"{order.amount_minor} 分", at)
    return paid


def queue_kind_label(kind: str) -> str:
    """待办的种类 → 中文。认不出的直接显示原始键（和用量页同一个口径）。"""
    return {
        ops.AMOUNT_MISMATCH: "回调金额不符",
        ops.TXN_REPLAY: "渠道流水被重复使用",
        ops.LATE_PAYMENT_NO_SEAT: "关单后到账且没有空位",
        ops.UNKNOWN_ORDER: "回调里的订单号不存在",
        ops.CALLBACK_REFUSED: "回调被拒",
        ops.ACCOUNT_DEAD: "号的会话过期（要重新收割）",
        ops.V2_PENDING_DELETION: "迁移来的注销申请（要填等待期到哪天）",
    }.get(kind, kind)
