"""这个人应该坐到哪个号上。

多账号之后，「有没有位子」不再是一个全局问题，而是「哪个号还有位子」。
两条规则是访谈定下来的，它们决定了这个文件的形状：

**先填满再开新号。** 同档位、还装得下的号里，选人最多的那个。号用得越满，
空号留得越久——而空号是独享唯一的去处。平手取最早入池的，这样分布是确定的、
可解释的，而不是随机的。

**座位上限取车上最小的车型。** 一个号上坐了一位 3 人车的乘客，这辆车最多
就只能坐 3 个人，后来买 5 人车的也是这 3 个人之一。这样「我买的是 5 人车，
最多 5 个人和我共用」这句话永远成立；反过来把第 4 个人塞进去，3 人车的那位
就比自己买的挤了——而用户是照自己买的车型理解这件事的。

## 「占着」包括还没付钱的那 15 分钟

下单即占座（`orders.create_on` 写的 `hold_account_id` / `hold_seat`）。不算它的话，
三个人同时下单会卖出四个位子——每个人都以为自己买到了。所以这辆车「坐着几个人」
和「最多坐几个」都由**两份来源**共同决定：席位绑定表，和还没关单的订单。

## 位子是按号作用域的

每个号都有自己的 seat-1。所以任何「一个位子」的说法都必须带上号，
而这也是**唯一索引 `uniq_seat_held`** 存在的理由：一辆车上的一个位子只能有
一个人，两个人在同一个位子上意味着他们互相看得见对方的对话。
"""
from __future__ import annotations

import sqlite3

from . import clock, serviceability
from .errors import SoldOut
from .seats import HELD

# 一辆车最多能有几个位子。5 人车是卖的最大的车型，所以五位。
# 席位号本身（`seat-N`）是镜像认的形状，改不得；这里只是说一辆车最多几位。
MAX_SEATS = 5


def seat_names(cap: int) -> tuple[str, ...]:
    return tuple(f"seat-{index}" for index in range(1, cap + 1))


# ---------------------------------------------------------------- 两份占用来源


def _occupied_rows(conn: sqlite3.Connection, account_id: str) -> list[sqlite3.Row]:
    """占着这个号的位子的每一行：`(seat, vehicle)`，绑定的和占位的都在内。

    两次查询合成一份结果，是因为下面每个问题（坐了几个人、车能装几个、
    下一个空位在哪）都要同时看这两份。分开算就会出现「人数说满了、
    空位说还有」这种自相矛盾，而它只在并且只在待支付订单存在时出现。
    """
    rows = conn.execute(
        f"""SELECT seat, vehicle FROM seat_bindings
            WHERE account_id=? AND state IN ({','.join('?' * len(HELD))})""",
        (account_id, *HELD),
    ).fetchall()
    holds = conn.execute(
        """SELECT hold_seat AS seat, seats AS vehicle FROM orders
           WHERE status='pending' AND hold_account_id=? AND hold_seat <> ''""",
        (account_id,),
    ).fetchall()
    return [*rows, *holds]


def occupants_on(conn: sqlite3.Connection, account_id: str) -> int:
    """这个号上现在占着几个位子。

    `retained` 也算——那是「到期了但位子还留着」的人，他还能续费回来。
    不算的话，就把一个还能回来的人的位子卖给了别人，而他回来时车满了。
    """
    return len(_occupied_rows(conn, account_id))


def seat_cap_on(conn: sqlite3.Connection, account_id: str) -> int:
    """这辆车现在最多能坐几个人：占着的所有行里最小的车型。空号是 0。

    `vehicle = 0` 是迁移来的旧行（它们只记了席位号，没有车型）。当成
    「未知」而不是「0 人车」：忽略它，别让它把整辆车的上限压成 0。
    """
    caps = [int(row["vehicle"]) for row in _occupied_rows(conn, account_id)
            if int(row["vehicle"]) > 0]
    return min(caps) if caps else 0


def held_seats_on(conn: sqlite3.Connection, account_id: str) -> set[str]:
    """这个号上已经被占掉的位子号。"""
    return {str(row["seat"]) for row in _occupied_rows(conn, account_id)}


def _is_free_car(conn: sqlite3.Connection, account_id: str) -> bool:
    """这辆车是不是免费车队的。

    **问的是那辆车，不是现在是谁在挑号。** 免费车队的规则（不设每车上限）
    挂在车身上，不挂在调用点上：任何一条路走到这辆车都得守同一条规矩；
    做成参数的话，忘了传的那个调用点就是那个出错的调用点。
    """
    row = conn.execute("SELECT purpose FROM accounts WHERE account_id=?",
                       (account_id,)).fetchone()
    return row is not None and row["purpose"] == "free"


def has_room_on(conn: sqlite3.Connection, account_id: str, vehicle: int) -> bool:
    """这位乘客能不能坐上这个号。

    车上一个人都没有时，什么车型都装得下。

    `seat_cap_on` 返回 0 的意思是**还看不出来**（车上只有迁移来的旧行，它们
    没记车型）。这时按新乘客的车型算，而不是按 0 算——按 0 算的话，
    `min(0, 车辆)` 是 0，这辆车再也接不了任何人，而它其实空着一半。
    这是测试抓到的：一份迁移数据不该让一辆车永久停运。

    **免费车队不设每车上限。** 用户 2026-10-16 当面定的口径是「一个号挂几十个人
    也无所谓，号池多每个号负载就小一点、号池少就大一点」——意思是不因为
    「这辆车满了」把免费用户挡在门外，位子照发，每人分到的额度自然变小。
    付费车一个字都没改：那才是「我买的是 5 人车」那句话守的东西。
    """
    n = occupants_on(conn, account_id)
    if n == 0:
        return True
    if _is_free_car(conn, account_id):
        return True
    cap = seat_cap_on(conn, account_id) or vehicle
    return n < min(cap, vehicle)


def next_seat_on(conn: sqlite3.Connection, account_id: str, vehicle: int) -> str:
    """这个号上最低的空位号。空位按**他上来之后**的上限算。

    上限取 `min(车现在的上限, 他买的车型)`——他的到来只会让车更小，
    不会更大，所以他不会拿到一个超出上限的席位号。

    免费车是唯一例外：上限之内找不到空位就接着往下编（`seat-15`、`seat-16`……）。
    席位号只是镜像认的一个名字，多出来的号没有任何别的含义。
    """
    cap = min(seat_cap_on(conn, account_id) or vehicle, vehicle)
    taken = held_seats_on(conn, account_id)
    free = [name for name in seat_names(cap) if name not in taken]
    if free:
        return free[0]
    if _is_free_car(conn, account_id):
        index = cap
        while True:
            index += 1
            name = f"seat-{index}"
            if name not in taken:
                return name
    # `has_room_on` 说装得下，这里却找不到空位：两处对「几个位子」的看法
    # 不一致。报出来而不是硬塞一个 seat-N——硬塞会和一个已经在用的人撞号，
    # 而两个人坐在同一个席位上就是互相看得见对方的对话。
    raise SoldOut("这个号上没有空位了")


# ---------------------------------------------------------------- 挑号


def _candidates(conn: sqlite3.Connection, tier: str,
                purpose: str = "paid") -> list[sqlite3.Row]:
    """能被派人的号：同档位、同用途、状态正常、不是独享。

    独享号被排除是因为它只服务一个人——`exclusive_user` 有值就是独享，
    再往上面派人等于把那个人的独享变成了拼车。

    `purpose` 默认 `'paid'`（卖钱的那些号），**免费车队传 `'free'`**：
    两条车队互不串门是产品要求，而不是性能优化——把付费的人放进免费车队，
    等于白送；反过来是拿付费号去补贴免费用户。默认值让原来的调用点一个都不用改。
    """
    return [r for r in serviceability.inventory_on(conn)
            if r["tier"] == tier and r["purpose"] == purpose]


def pick_on(conn: sqlite3.Connection, tier: str, vehicle: int,
            exclusive: bool = False, purpose: str = "paid") -> str:
    """挑一个号。挑不到就 `SoldOut`。

    拼车：人最多的那个（先填满），平手取最早入池的；**空号排在最后**，
    因为空号是人最少的那个，而空号要留给独享。

    **免费车队反过来：人最少的那个。** 付费车「先填满」是为了把空号留给独享，
    而免费车没有独享这回事；用户定的口径是「不管有多少免费用户，都**均摊**到
    这些免费的号池上」。所以这里按人数**升序**挑——均摊不是一句口号，
    它就是这个比较符号。

    独享：**只上空号**。往一个已经有人的号上派独享，等于把原来那几个人
    的拼车变成了别人的独享——他们买的东西被改了。
    """
    rows = _candidates(conn, tier, purpose)
    if exclusive:
        for row in rows:
            if row["occupants"] == 0:
                return row["account_id"]
        raise SoldOut("独享暂时售罄")

    spread = purpose == "free"
    best: tuple[int, int, str] | None = None      # (人数, -入池时间, 号)
    for row in rows:
        if purpose != "free" and row["occupants"] >= min(row["cap"] or vehicle, vehicle):
            continue
        key = (row["occupants"], -int(row["created_at"]),
               row["account_id"])
        if best is None or (key[:2] < best[:2] if spread else key[:2] > best[:2]):
            best = key
    if best is None:
        raise SoldOut("这个档位的车位暂时卖满了")
    return best[2]


def seats_left_on(conn: sqlite3.Connection, tier: str, vehicle: int,
                  exclusive: bool = False, purpose: str = "paid", snapshot=None) -> int:
    """这个档位、这种车型还能卖出去几个席位。空号按它装得下这么多算。

    商品页拿它显示「还剩几个」。它必须和 `pick_on` 说同一件事——
    页面说还有、点下去却售罄，是把用户当成了并发事故的报错页。
    有一个测试就钉着这个等价关系：`seats_left_on > 0` 当且仅当 `pick_on` 不抛。

    **免费车队它数的是「还有几辆车能收你」**，不是还空着几个位子：既然免费车
    不设每车上限（见 `has_room_on`），一辆活着的车就永远还能再收一个人。
    两个数在这里是同一件事的正反面，而页面上只用得到「大于零吗」。
    """
    total = 0
    rows = serviceability.inventory_on(conn) if snapshot is None else snapshot
    for row in rows:
        if row["tier"] != tier or row["purpose"] != purpose:
            continue
        if purpose == "free":
            total += 1
            continue
        if exclusive:
            total += 1 if row["occupants"] == 0 else 0
            continue
        cap = min(row["cap"] or vehicle, vehicle)
        total += max(0, cap - row["occupants"])
    return total


# ---------------------------------------------------------------- 上位


def reserve_on(conn: sqlite3.Connection, tier: str, vehicle: int,
               exclusive: bool = False, purpose: str = "paid") -> tuple[str, str]:
    """挑号 + 挑位子，**只回答不写库**。返回 `(account_id, seat)`。

    下单用它：结果存进订单的 `hold_account_id` / `hold_seat`，那两列就是
    这次的占位。付款时再把它变成真正的绑定（`assign_on`）。

    这个划分是有意的：下单和付款中间隔着 15 分钟，中间可能什么都会变，
    而「占着哪辆车的哪个位子」必须在**下单那一刻**定下来并写进订单，
    否则用户付完钱拿到的位子和他下单时看到的不是同一个。
    """
    account_id = pick_on(conn, tier, vehicle, exclusive, purpose)
    return account_id, next_seat_on(conn, account_id, vehicle)


def assign_on(conn: sqlite3.Connection, entitlement_id: str, tier: str,
              vehicle: int, exclusive: bool = False, at: int | None = None,
              account_id: str = "", seat: str = "") -> tuple[str, str]:
    """把席位绑给一张权益，返回 `(account_id, seat)`。

    给了 `account_id` / `seat` 就是**兑现一次占位**（下单时挑好的那一个），
    没给就现挑一个。兑现时不重新挑号：用户下单时看到的是哪辆车，
    付款后就该是哪辆车，中间他可能已经截了图、告诉了朋友。

    已占座位返回 SoldOut，让已到账订单进入结算；唯一索引 `uniq_seat_held`
    仍作为最后一道约束，防止其他写入路径把两个人放进同一个席位。
    """
    at = clock.now() if at is None else at
    if not account_id:
        account_id = pick_on(conn, tier, vehicle, exclusive)
    candidate = serviceability.get_on(conn, account_id)
    if (candidate is None or candidate["tier"] != tier
            or candidate["exclusive_user"] is not None
            or not has_room_on(conn, account_id, vehicle)
            or (exclusive and occupants_on(conn, account_id))):
        raise SoldOut("reserved account is no longer serviceable")
    if seat and seat in held_seats_on(conn, account_id):
        raise SoldOut("reserved seat is no longer available")
    if not seat:
        seat = next_seat_on(conn, account_id, vehicle)
    conn.execute(
        """INSERT INTO seat_bindings(entitlement_id, seat, state, reason,
                                     assigned_at, account_id, vehicle)
           VALUES (?,?,?,'assign',?,?,?)""",
        (entitlement_id, seat, "active", at, account_id, vehicle),
    )
    if exclusive:
        conn.execute("UPDATE accounts SET exclusive_user=(SELECT user_id FROM entitlements"
                     " WHERE entitlement_id=?) WHERE account_id=?",
                     (entitlement_id, account_id))
    return account_id, seat
