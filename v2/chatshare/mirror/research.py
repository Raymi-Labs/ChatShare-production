"""研究额度投影：把号上的读数换成本席位还能用几次（方案 3.6、PRD 06 Q57/Q64）。

**深度研究是唯一一个读写都可核实的额度**，所以只有它做硬分配。依据：
`docs/design-v2/notes/quota-reality.md` 第二节（2026-09-24 实测）：

  Plus 研究完成：25 → 24；Pro：250 → 249；**开始后停止不退额度**（已经扣了）。

事实与推论分开写：

  * **已实测**（`work/project-leader/rebuild-v2/research/V2-image-upload-quota.md`）：
    生图**不扣**上游的 `image_gen` 桶（120 → 120，多点重复为 0）；上传**会扣**
    `file_upload`（80 → 79）。
  * **只是推断**：上传的扣减机理。「扣次发生在文件随消息送达上游并被处理之后，
    不是选中文件把它传上去这一步」——两次上传的上游调用序列相同，差别只在第二次
    之后文件真的送达了。单文件样本无法区分「按文件个数扣」与「按一次操作扣」。
  * 因此**生图与上传都不做硬分配**（一个不随使用减少的读数不能作为「还剩几次」
    的依据；上传的扣减机理未证实，按它分配会出现账实不符）。它们只报上游读数，
    界面必须显示成「上游现在报剩余多少」，不能显示成承诺的次数。
  * 上传若要计数，口径只能是**「用户真的发出去的一次带附件上传」**，不是
    「用户点了附件按钮」（同一次实测：只上传不发送的那次，4.6 分钟后读数仍是 80）。

额度按席位切分：一个号 25 次 / 30 天（Plus，从首次使用起算），车上 5 个席位各 5 次。
**试用乘客不能用已经分给付费席位的那部分**（第 4 章 4.2），只能用车上还没分配的，
没有剩余时看到「深度研究暂不可用」。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from chatshare import clock
from chatshare.db import Db
from chatshare.errors import NotFound

# 读完上游之后，我们只认这一个功能的读数做分配。名字来自上游的 feature_name。
RESEARCH = "deep_research"

# 只观测、不承诺的三个桶。它们的读数可以给界面看，但不能拿来算「还剩几次」。
OBSERVED = ("image_gen", "file_upload", "paste_text_to_file")

# 一个额度周期的总量。实测值，不是文档推算：Plus 25 次 / 30 天（从首次使用起算），
# Pro 250 次。**「5 小时 50 次」是普通消息的总量窗口，和深度研究是两个桶**
# （quota-reality 第四节），按 50 分会让一半的乘客以为还有额度却用不了。
CAPACITY: dict[str, int] = {"plus": 25, "pro": 250}

# 深度研究的一个周期长度。上游报的是「还有多久恢复」，周期固定 30 天，
# 所以本周期起点 = 恢复时刻 − 这个数。
CYCLE_DAYS = 30


@dataclass(frozen=True)
class Bucket:
    """上游报的一个额度桶，原样。"""

    feature: str
    remaining: int
    reset_after: int | None


@dataclass(frozen=True)
class SeatInfo:
    """这个用户坐在哪、这辆车有几个座位、已经坐了几个付费的、他是不是试用的。

    **`seats` 是车的座位数，不是「当前坐了几个人」。** 按坐了几个人切分是错的：
    三个人拼车、只有一个人先上车时，那个人会看到整车的额度并把它用光，
    后面上车的人一分钱没少花却什么都没分到。按座位数切分才是稳的——
    每个人的份额从他上车那天就定下来，不随别人上下车而变。
    """

    index: int      # 第几号座位（0 起，按入座先后）
    seats: int      # 这辆车的座位数（1/3/5）
    occupied: int   # 当前坐着的付费乘客数
    trial: bool


@dataclass(frozen=True)
class SeatQuota:
    """界面要的两样东西：还剩几次、下次什么时候恢复（PRD 第 64 题）。"""

    remaining: int
    share: int  # 本席位这一个周期分到的
    resets_at: int  # 0 = 本周期还没用过，恢复时间从首次使用起算
    note: str = ""


# ---------------------------------------------------------------------------
# 读上游
# ---------------------------------------------------------------------------

def buckets(payload: object) -> dict[str, Bucket]:
    """从 `conversation/init` 的响应里读出全部额度桶。

    **全部保留，不做白名单裁剪**：上游多给一个桶是信息，旧系统按固定 5 个名字
    挑着读，隐藏的桶会被静默丢掉（V2 实测专门排除过这个盲点）。
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("limits_progress"), list):
        return {}
    out: dict[str, Bucket] = {}
    for item in payload["limits_progress"]:
        if not isinstance(item, dict):
            continue
        name = item.get("feature_name")
        remaining = item.get("remaining")
        if not isinstance(name, str) or not isinstance(remaining, int):
            continue
        reset_after = item.get("reset_after")
        out[name] = Bucket(name, remaining,
                           reset_after if isinstance(reset_after, int) else None)
    return out


def observed(payload: object) -> dict[str, int]:
    """只观测的额度读数（生图、上传、粘贴转文件）。上游报多少就是多少。

    这张表上的数字**不是承诺**：生图实测不随使用减少，上传的扣减机理只是推断。
    界面要显示成「上游读数」。
    """
    table = buckets(payload)
    return {name: table[name].remaining for name in OBSERVED if name in table}


# ---------------------------------------------------------------------------
# 切分与投影
# ---------------------------------------------------------------------------

def _shares(capacity: int, seats: int) -> list[int]:
    """把总量切成每席一份。除不尽的余数轮转给前面的席位。

    25 ÷ 5 恰好整除；25 ÷ 4 有人多拿 1 次（7/6/6/6），否则剩下的那 1 次谁也拿不到。
    """
    if seats <= 0:
        return []
    base, extra = divmod(capacity, seats)
    return [base + (1 if i < extra else 0) for i in range(seats)]


def project(payload: object, *, tier: str, seat: SeatInfo, used: int = 0,
            now: int | None = None) -> SeatQuota:
    """把 `conversation/init` 的响应投影成本席位的余量。"""
    return project_reading(buckets(payload).get(RESEARCH), tier=tier, seat=seat, used=used,
                           now=now)


def project_reading(reading: Bucket | None, *, tier: str, seat: SeatInfo, used: int = 0,
                    now: int | None = None) -> SeatQuota:
    """投影的正文。`reading` 是上游报的那一个桶，没有就是「没有额度」。

    `used` 是本席位这一个周期已经用掉的次数。深度研究的消费台账不在本模块，
    调用方拿不到就取默认的 0——那时算出来的是**上限**，自己已经用掉的那几次
    没有被减掉，「以为还有额度却用不了」就是这么来的。
    """
    now = now or clock.now()
    capacity = CAPACITY.get(tier)
    if capacity is None:
        return SeatQuota(0, 0, 0, "这个档位没有研究额度")

    if reading is None:
        # 上游没报这个桶：按「没有剩余」处理。宁可保守，也不能拿一个不存在的读数
        # 当额度发出去（也不静默当成满额）。
        return SeatQuota(0, 0, 0, "上游没有报深度研究额度")

    if seat.seats <= 0:
        # 车上没有付费席位（福利号、或者还没有人买票）：没有人预留份额，
        # 整份都算「还没分配」，试用可以用（第 4 章 4.2）。
        share = capacity
        note = ""
    else:
        shares = _shares(capacity, seat.seats)
        if seat.trial:
            # 试用只能用**空座位**的那一份——已经分给付费乘客的不能动。
            # 满员车的空座位是 0，这时他看到「深度研究暂不可用」，这是对的。
            share = sum(shares[seat.occupied:])
            note = "深度研究暂不可用" if share <= 0 else ""
        else:
            share = shares[seat.index] if seat.index < len(shares) else 0
            note = ""

    # 两个上限取小的那个：本席位这一份里自己还剩的，和账号上游读数里真正剩下的
    #（后者含同车别人和我们看不到的外部消耗）。
    remaining = max(0, min(reading.remaining, share - used))
    return SeatQuota(remaining, share, _resets_at(reading, capacity, now), note)


def _resets_at(reading: Bucket, capacity: int, now: int) -> int:
    """下次恢复时间。

    `reset_after` 只在**桶已经被用过**（读数低于总量）时才拿来算绝对时刻——
    实测里未使用的桶报的是「当前时间 + 窗口长度」，每次读都在漂移，拿它当
    恢复时间会显示一个永远往后跑的日期。没用过的桶返回 0，界面写
    「从首次使用起 30 天」。
    """
    if reading.remaining >= capacity or reading.reset_after is None:
        return 0
    return now + reading.reset_after


# ---------------------------------------------------------------------------
# 席位上下文
# ---------------------------------------------------------------------------

async def seat_of(db: Db, *, account_id: str, user_id: str, now: int | None = None) -> SeatInfo:
    """算出这个人在这个号上是第几号席位、车上几个付费席位、是不是试用乘客。

    席位是追加式的（commerce/seats.py）：一个权益在同一个号上只有一行
    state='active'，所以按行号排序就是座位号。
    """
    now = now or clock.now()

    def job(conn: sqlite3.Connection) -> SeatInfo:
        rows = conn.execute(
            "SELECT e.user_id, e.vehicle FROM seats s JOIN entitlements e"
            " ON e.entitlement_id = s.entitlement_id"
            " WHERE s.account_id=? AND s.state='active' AND e.state='active' AND e.ends_at>?"
            " ORDER BY s.id",
            (account_id, now),
        ).fetchall()
        members = [str(row["user_id"]) for row in rows]
        index = members.index(user_id) if user_id in members else 0
        # 一辆车上的席位车型一致，取第一行就是这辆车的座位数。
        # 一个付费席位都没有时是 0：没有人预留份额，整份都算「还没分配」。
        seats = int(rows[0]["vehicle"]) if rows else 0
        trial = conn.execute(
            "SELECT 1 FROM trial_mounts WHERE user_id=? AND account_id=? AND state='active'"
            " LIMIT 1", (user_id, account_id)).fetchone() is not None
        return SeatInfo(index=max(index, 0), seats=seats, occupied=len(members), trial=trial)

    return await db.run_read(job)


# ---------------------------------------------------------------------------
# 界面上的额度（PRD 第 64 题）
# ---------------------------------------------------------------------------

# 最近一次从上游读到的读数，按号存。**进程内**：它只是界面上的一个显示值，
# 页面每次加载都会重新读到（`conversation/init` 就在这条路径上），重启后重新读一次
# 即可，不值得为它单开一张表——生产那套 feature_quota_snapshots 表 v2 还没有。
_last: dict[str, Bucket] = {}


def observe(account_id: str, payload: object) -> None:
    """把 `conversation/init` 里读到的读数记下来，供界面查询。

    只观察，不分配、不承诺：上游报多少记多少，改不改显示由 `project_reading` 决定。
    """
    reading = buckets(payload).get(RESEARCH)
    if reading is not None:
        _last[account_id] = reading


def _cycle_start(reading: Bucket, tier: str, now: int) -> int:
    """本周期从哪一刻开始。**没被用过的桶返回 0**（那一轮还没有人用过，用量必然是 0）。

    **不把周期编号存下来**：它随上游口径变，存下来就成了第二个事实来源。
    """
    resets_at = _resets_at(reading, CAPACITY.get(tier, 25), now)
    return max(0, resets_at - CYCLE_DAYS * clock.DAY) if resets_at else 0


async def used_in_cycle(db: Db, owner_id: str, tier: str, account_id: str,
                        cycle_start: int, now: int) -> int:
    """本席位这一个周期用掉了几次深度研究。

    归属键是 `owner_id`：额度按席位切，而席位的所有者就是他。
    **按人算而不是按号算**——同一个人换号之后，他已经用掉的次数要跟着走，
    否则换一次号额度就白送回一次。
    """
    if cycle_start <= 0:
        return 0

    def job(conn: sqlite3.Connection) -> int:
        return conn.execute(
            "SELECT COUNT(*) FROM quota_uses WHERE entitlement_id IN ("
            "  SELECT entitlement_id FROM entitlements WHERE user_id = ?)"
            " AND at > ? AND at <= ?",
            (owner_id, cycle_start, now),
        ).fetchone()[0]

    return await db.run_read(job)


async def consume(db: Db, *, turn_id: str, owner_id: str, at: int | None = None) -> bool:
    """记一次深度研究消费。**同一次生成不重复计**（靠主键冲突，不靠调用方判断）。

    返回 True 表示这一次真的记上了。重放（同一个 `turn_id`）返回 False。
    """
    now = clock.now() if at is None else at

    def job(conn: sqlite3.Connection) -> bool:
        row = conn.execute(
            "SELECT entitlement_id FROM entitlements WHERE user_id=? AND state='active'"
            " ORDER BY ends_at DESC LIMIT 1", (owner_id,)).fetchone()
        if row is None:
            # 试用与 Free 没有月票，所以没有可记的席位。它们的额度本来就只是
            # 展示上游读数（`quota-reality` 第二节），不做硬分配。
            return False
        cur = conn.execute(
            "INSERT OR IGNORE INTO quota_uses(entitlement_id, turn_id, at) VALUES (?,?,?)",
            (row["entitlement_id"], turn_id, now))
        return cur.rowcount == 1

    return await db.run_write(job)


async def quota_view(db: Db, owner_id: str, *, now: int | None = None) -> dict:
    """界面上要的两样：本席位的剩余次数、下次恢复时间（PRD 第 64 题）。

    还没有读数时**不给数字**——一个猜出来的「剩余 N 次」比不显示更坏
    （quota-reality 第四节：按错误的数字分配，一半的人会以为还有额度却用不了）。
    """
    now = now or clock.now()
    place = await db.run_read(lambda conn: _place_on(conn, owner_id, now))
    if place is None:
        # 没有席位 = 这里没有他要的东西。注入脚本拿到非 200 就不渲染那一格，
        # 这正是想要的（比显示一个「剩余 0 次」好）。
        raise NotFound("这个席位没有深度研究额度")
    reading = _last.get(place.account_id)
    if reading is None:
        raise NotFound("研究额度读数尚未同步")

    seat = await seat_of(db, account_id=place.account_id, user_id=owner_id, now=now)
    cycle_start = _cycle_start(reading, place.tier, now)
    used = await used_in_cycle(db, owner_id, place.tier, place.account_id, cycle_start, now)
    quota = project_reading(reading, tier=place.tier, seat=seat, used=used, now=now)
    return {"remaining": quota.remaining, "share": quota.share,
            "resets_at": quota.resets_at, "note": quota.note}


@dataclass(frozen=True)
class Place:
    """这个归属键的人现在坐在哪个号上、什么档位。"""

    account_id: str
    tier: str


def _place_on(conn: sqlite3.Connection, owner_id: str, now: int) -> Place | None:
    """付费席位的座位；没有就找他正在坐的试用挂载。都不是就是 Free，没有额度。

    付费与试用用户的归属键都是 user_id（history.owner_key_for_user）。
    """
    row = conn.execute(
        "SELECT s.account_id AS account_id, a.plan_type AS plan_type"
        " FROM seats s"
        " JOIN entitlements e ON e.entitlement_id = s.entitlement_id"
        " JOIN accounts a ON a.account_id = s.account_id"
        " WHERE e.user_id=? AND s.state='active' AND e.state='active' AND e.ends_at>?"
        " ORDER BY s.id DESC LIMIT 1", (owner_id, now)).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT m.account_id AS account_id, a.plan_type AS plan_type"
            " FROM trial_mounts m JOIN accounts a ON a.account_id = m.account_id"
            " WHERE m.user_id=? AND m.state='active' ORDER BY m.id DESC LIMIT 1",
            (owner_id,)).fetchone()
    if row is None:
        return None
    return Place(str(row["account_id"]), str(row["plan_type"]))
