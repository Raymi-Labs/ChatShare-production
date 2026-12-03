"""价目表（方案 5.2、docs/PRICING.md）。

只上架 18 项：Plus/Pro × 独享/三人车/五人车 × 7/30/90 天。

这张源码表只是**初始目录**。商品存在 SQLite 里，运行时一律读库
（PRICING.md：「商品保存在 SQLite，更新源码本身不会替换商品」），
所以改价要改库，不是改这里。
"""
from __future__ import annotations

from dataclasses import dataclass
import sqlite3

from chatshare import clock
from chatshare.db import Db
from chatshare.errors import NotFound

TIERS = ("plus", "pro")
VEHICLES = (1, 3, 5)          # 1=独享 3=三人车 5=五人车
DURATIONS = (7, 30, 90)

SOLO = 1
SHARED = (3, 5)

# 分。来源 docs/PRICING.md（2026-09-20 批准）。
_PRICE_MINOR: dict[tuple[str, int], dict[int, int]] = {
    ("plus", 1): {7: 6200, 30: 15400, 90: 43100},
    ("plus", 3): {7: 2100, 30: 5100, 90: 14300},
    ("plus", 5): {7: 1200, 30: 3100, 90: 8700},
    ("pro", 1): {7: 27200, 30: 68000, 90: 190400},
    ("pro", 3): {7: 9100, 30: 22700, 90: 63500},
    ("pro", 5): {7: 5400, 30: 13600, 90: 38100},
}


@dataclass(frozen=True)
class Offer:
    offer_id: str
    tier: str
    vehicle: int
    days: int
    price_minor: int

    @property
    def seconds(self) -> int:
        return self.days * clock.DAY


def make_offer_id(tier: str, vehicle: int, days: int) -> str:
    """`plus-3-30d`。这是给人看的目录号，不是 ids 里那种不透明编号。"""
    return f"{tier}-{vehicle}-{days}d"


def catalog() -> tuple[Offer, ...]:
    return tuple(
        Offer(make_offer_id(tier, vehicle, days), tier, vehicle, days, price)
        for (tier, vehicle), by_days in _PRICE_MINOR.items()
        for days, price in by_days.items()
    )


def _lookup(tier: str, vehicle: int, days: int) -> int:
    try:
        return _PRICE_MINOR[(tier, vehicle)][days]
    except KeyError:
        raise NotFound(f"价目表里没有这项商品: {tier}/{vehicle}人/{days}天") from None


def price_of(tier: str, vehicle: int, days: int) -> int:
    """源码目录价（分）。升级差价公式按 30 天口径取价，用 price_30d。"""
    return _lookup(tier, vehicle, days)


def price_30d(tier: str, vehicle: int) -> int:
    return _lookup(tier, vehicle, 30)


def price_index() -> dict[tuple[str, int], int]:
    """(档位, 车型) → 30 天价。升级差价用这一份。"""
    return {(tier, vehicle): by_days[30] for (tier, vehicle), by_days in _PRICE_MINOR.items()}


def _from_row(row: sqlite3.Row) -> Offer:
    return Offer(row["offer_id"], row["tier"], int(row["vehicle"]), int(row["days"]),
                 int(row["price_minor"]))


async def sync(db: Db) -> int:
    """把 18 项写进库。幂等；不动目录里的其他行。"""
    def job(conn: sqlite3.Connection) -> int:
        for offer in catalog():
            conn.execute(
                """INSERT INTO offers(offer_id, tier, vehicle, days, price_minor, listed)
                   VALUES (?,?,?,?,?,1)
                   ON CONFLICT(offer_id) DO UPDATE SET
                     tier=excluded.tier, vehicle=excluded.vehicle, days=excluded.days,
                     price_minor=excluded.price_minor, listed=1""",
                (offer.offer_id, offer.tier, offer.vehicle, offer.days, offer.price_minor),
            )
        return len(catalog())

    return await db.run_write(job)


async def load(db: Db, offer_id: str) -> Offer:
    row = await db.run_read(lambda conn: conn.execute(
        "SELECT * FROM offers WHERE offer_id=? AND listed=1", (offer_id,)).fetchone())
    if row is None:
        raise NotFound(f"商品不存在或已下架: {offer_id}")
    return _from_row(row)


async def listed(db: Db, *, tier: str | None = None, vehicle: int | None = None,
                 days: int | None = None) -> list[Offer]:
    """在售商品，按档位/车型/天数筛。三个条件都可省。"""
    clauses = ["listed=1"]
    args: list[object] = []
    for column, value in (("tier", tier), ("vehicle", vehicle), ("days", days)):
        if value is not None:
            clauses.append(f"{column}=?")
            args.append(value)
    rows = await db.run_read(lambda conn: conn.execute(
        f"SELECT * FROM offers WHERE {' AND '.join(clauses)}"
        " ORDER BY tier, vehicle, days", args).fetchall())
    return [_from_row(row) for row in rows]


async def db_price_index(db: Db) -> dict[tuple[str, int], int]:
    """现行 30 天价，(档位, 车型) → 分。升级差价按现行目录算，不按历史快照。"""
    rows = await db.run_read(lambda conn: conn.execute(
        "SELECT tier, vehicle, price_minor FROM offers WHERE listed=1 AND days=30").fetchall())
    return {(row["tier"], int(row["vehicle"])): int(row["price_minor"]) for row in rows}
