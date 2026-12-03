"""价目表规则（方案 5.2、docs/PRICING.md）。"""
import asyncio

import pytest

from chatshare.commerce import offers
from chatshare.errors import NotFound

# docs/PRICING.md 原表（元），逐项抄下来当对照，不从实现里反推。
PRICING = {
    ("plus", 5): {7: 12, 30: 31, 90: 87},
    ("plus", 3): {7: 21, 30: 51, 90: 143},
    ("plus", 1): {7: 62, 30: 154, 90: 431},
    ("pro", 5): {7: 54, 30: 136, 90: 381},
    ("pro", 3): {7: 91, 30: 227, 90: 635},
    ("pro", 1): {7: 272, 30: 680, 90: 1904},
}


def run(coro):
    return asyncio.run(coro)


def test_只上架18项商品(db):
    run(offers.sync(db))
    listed = run(offers.listed(db))
    assert len(listed) == 18
    assert len({o.offer_id for o in listed}) == 18
    assert {(o.tier, o.vehicle, o.days) for o in listed} == {
        (tier, vehicle, days) for (tier, vehicle), by_days in PRICING.items()
        for days in by_days}


def test_价格与定价表逐项一致(db):
    run(offers.sync(db))
    for offer in run(offers.listed(db)):
        expected = PRICING[(offer.tier, offer.vehicle)][offer.days] * 100
        assert offer.price_minor == expected, f"{offer.offer_id} 价格不符"


def test_同步是幂等的(db):
    """重复执行不涨行数，也不改价格。"""
    run(offers.sync(db))
    run(offers.sync(db))
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM offers").fetchone()[0] == 18


def test_按档位车型天数查(db):
    run(offers.sync(db))
    assert [o.offer_id for o in run(offers.listed(db, tier="pro", vehicle=1))] == [
        "pro-1-7d", "pro-1-30d", "pro-1-90d"]
    assert run(offers.listed(db, vehicle=5, days=7)) != []
    assert {o.tier for o in run(offers.listed(db, days=90))} == {"plus", "pro"}
    assert run(offers.listed(db, tier="plus", days=1)) == []


def test_下架的商品查不到(db):
    run(offers.sync(db))
    with db.write() as conn:
        conn.execute("UPDATE offers SET listed=0 WHERE offer_id='plus-5-30d'")
    with pytest.raises(NotFound):
        run(offers.load(db, "plus-5-30d"))
    assert "plus-5-30d" not in {o.offer_id for o in run(offers.listed(db))}


def test_30天价索引齐全(db):
    """升级差价按 30 天口径取价，六组都要有。"""
    run(offers.sync(db))
    index = run(offers.db_price_index(db))
    assert index[("plus", 1)] == 15400
    assert index[("plus", 5)] == 3100
    assert index[("pro", 1)] == 68000
    assert set(index) == set(PRICING)
