"""商品目录。

**源码里的价格只是种子，运行时读库。** 改价是改一行 SQL，不是发一个版本——
否则每次调价都要重新部署，而调价是运营动作不是工程动作。

18 项，全部来自 `docs/PRICING.md`（2026-09-20 用户批准）：
按档位（Plus/Pro）× 车型（5 人车 / 3 人车 / 独享）× 时长（7/30/90 天）。

**车型就是 `seats`**：车能装几个人就是几人车，独享是 1。没有单独的
`vehicle` 列——两个同义的列迟早会不一致。

**独享不是「第 4 种车」**，它是同一张表里 seats=1 的一行。差别只有一条：
一人一个号。所以它在分座那边只上空号，而在额度那边整份额度归他一个人。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

# 价格单位是分。结构是 (档位, 席位数, 天数) -> 分，和 PRICING.md 的那张表
# 一一对应，方便逐行核对。
SEED = {
    # Plus · 5 人拼车
    ("plus", 5, 7): 1200, ("plus", 5, 30): 3100, ("plus", 5, 90): 8700,
    # Plus · 3 人拼车
    ("plus", 3, 7): 2100, ("plus", 3, 30): 5100, ("plus", 3, 90): 14300,
    # Plus · 独享
    ("plus", 1, 7): 6200, ("plus", 1, 30): 15400, ("plus", 1, 90): 43100,
    # Pro · 5 人拼车
    ("pro", 5, 7): 5400, ("pro", 5, 30): 13600, ("pro", 5, 90): 38100,
    # Pro · 3 人拼车
    ("pro", 3, 7): 9100, ("pro", 3, 30): 22700, ("pro", 3, 90): 63500,
    # Pro · 独享
    ("pro", 1, 7): 27200, ("pro", 1, 30): 68000, ("pro", 1, 90): 190400,
}

# 独享的席位数。写成一个常量，因为「1 就是独享」这条判断在下面多处用到。
EXCLUSIVE_SEATS = 1

# 商品页默认选中的那个。PRD Q47 要「默认 30 天」，只展示 30 天，
# 7/90 折叠进「其他时长」。
DEFAULT_DAYS = 30


@dataclass(frozen=True)
class Offer:
    offer_id: str
    tier: str
    seats: int
    days: int
    price_minor: int

    @property
    def yuan(self) -> str:
        """给人看的价格。整元不显示小数——`¥51` 比 `¥51.00` 干净。"""
        if self.price_minor % 100 == 0:
            return f"¥{self.price_minor // 100}"
        return f"¥{self.price_minor / 100:.2f}"

    @property
    def exclusive(self) -> bool:
        return self.seats == EXCLUSIVE_SEATS

    @property
    def label(self) -> str:
        """给人看的商品名。独享不是「1 人拼车」——那样读起来像一个人拼车，
        而它恰恰是「不跟任何人拼」。"""
        if self.exclusive:
            return f"{self.tier.capitalize()} · 独享"
        return f"{self.tier.capitalize()} · {self.seats} 人拼车"

    @property
    def vehicle(self) -> int:
        """车型。和 `seats` 同一个数，这个名字是为了让调用处读起来在说车型。"""
        return self.seats


# 商品页上「车型」那一列的顺序：先大车（最常见的买法），独享排最后。
# 独享贵一个数量级，摆在前面会让人以为那是默认选项。
VEHICLE_ORDER = (5, 3, EXCLUSIVE_SEATS)

# 档位的展示顺序，以及它们各自的一句话说明。
TIERS = (
    ("plus", "Plus", "GPT-5.1、图像生成、深度研究、文件上传，和官方 Plus 一样。"),
    ("pro", "Pro", "同样的功能，模型和额度更高。"),
)


def vehicle_label(seats: int) -> str:
    """给人看的车型。独享不是「1 人拼车」——见 `Offer.label`。"""
    return "独享" if seats == EXCLUSIVE_SEATS else f"{seats} 人拼车"


def offer_id_of(tier: str, seat_count: int, days: int) -> str:
    """人看得懂的 id。它会出现在日志和运维 SQL 里，可读比不可枚举重要。"""
    return f"{tier}-{seat_count}-{days}d"


def sync_on(conn: sqlite3.Connection) -> None:
    """把种子写进库。幂等——重复执行不会改已经调过的价。

    用 `INSERT OR IGNORE` 而不是 upsert，正是为了这一点：
    运营在后台改了价，下次重启不该把它改回来。
    """
    for (tier, seat_count, days), price in SEED.items():
        conn.execute(
            """INSERT OR IGNORE INTO offers(offer_id, tier, seats, days, price_minor, listed)
               VALUES (?,?,?,?,?,1)""",
            (offer_id_of(tier, seat_count, days), tier, seat_count, days, price),
        )


def _row_to(row: sqlite3.Row) -> Offer:
    return Offer(offer_id=row["offer_id"], tier=row["tier"], seats=row["seats"],
                 days=row["days"], price_minor=row["price_minor"])


def get_on(conn: sqlite3.Connection, offer_id: str) -> Offer | None:
    row = conn.execute(
        "SELECT * FROM offers WHERE offer_id=? AND listed=1", (offer_id,)
    ).fetchone()
    return _row_to(row) if row else None


def listed_on(conn: sqlite3.Connection) -> list[Offer]:
    """在售商品，按档位、席位数、时长排。"""
    rows = conn.execute(
        "SELECT * FROM offers WHERE listed=1 ORDER BY tier, seats, days"
    ).fetchall()
    return [_row_to(row) for row in rows]
