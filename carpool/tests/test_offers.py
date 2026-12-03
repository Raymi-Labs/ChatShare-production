"""商品目录：18 项，价格逐项和 PRICING.md 对得上。

价格表在测试里再抄一遍，是故意的：抄写错误要么在这边、要么在那边，
两边同时错成同一个数才会漏掉，而那需要两个人都先看错同一行。
"""
from __future__ import annotations

import pytest

from carpool import offers

# docs/PRICING.md，2026-09-20 用户批准。单位是分。
PRICING = {
    ("plus", 5, 7): 1200, ("plus", 5, 30): 3100, ("plus", 5, 90): 8700,
    ("plus", 3, 7): 2100, ("plus", 3, 30): 5100, ("plus", 3, 90): 14300,
    ("plus", 1, 7): 6200, ("plus", 1, 30): 15400, ("plus", 1, 90): 43100,
    ("pro", 5, 7): 5400, ("pro", 5, 30): 13600, ("pro", 5, 90): 38100,
    ("pro", 3, 7): 9100, ("pro", 3, 30): 22700, ("pro", 3, 90): 63500,
    ("pro", 1, 7): 27200, ("pro", 1, 30): 68000, ("pro", 1, 90): 190400,
}


def test_the_catalogue_is_exactly_the_eighteen_approved_skus(db):
    listed = db.read_now(offers.listed_on)
    assert len(listed) == 18, f"在售 {len(listed)} 项"
    for offer in listed:
        key = (offer.tier, offer.seats, offer.days)
        assert key in PRICING, f"{offer.offer_id} 不在批准的价表里"
        assert offer.price_minor == PRICING[key], f"{offer.offer_id} 价格不符"
    # 反过来也要成立：批准的每一项都在架上，没有漏掉的组合。
    assert {(o.tier, o.seats, o.days) for o in listed} == set(PRICING)


def test_every_combination_of_tier_vehicle_and_length_exists(db):
    """三项各三种，缺一项就是「有人想买却点不出来」。"""
    listed = {(o.tier, o.seats, o.days) for o in db.read_now(offers.listed_on)}
    for tier in ("plus", "pro"):
        for seats in (5, 3, 1):
            for days in (7, 30, 90):
                assert (tier, seats, days) in listed, (tier, seats, days)


def test_a_price_changed_in_the_database_is_not_put_back(db):
    """价格是运营动作，不是工程动作：改价在后台改，重启不许把它改回去。"""
    db.write_now(lambda c: c.execute(
        "UPDATE offers SET price_minor=? WHERE offer_id='plus-5-30d'", (9900,)))
    db.write_now(offers.sync_on)
    row = db.read_now(lambda c: c.execute(
        "SELECT price_minor FROM offers WHERE offer_id='plus-5-30d'").fetchone())
    assert row["price_minor"] == 9900


def test_sync_is_idempotent(db):
    db.write_now(offers.sync_on)
    db.write_now(offers.sync_on)
    assert db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM offers").fetchone()[0]) == 18


def test_exclusive_reads_as_exclusive_not_as_one_person_carpooling(db):
    """「1 人拼车」读起来像一个人去拼车，而独享恰恰是不跟任何人拼。"""
    exclusive = db.read_now(lambda c: offers.get_on(c, "plus-1-30d"))
    assert exclusive.label == "Plus · 独享"
    assert exclusive.exclusive is True
    assert exclusive.vehicle == 1

    shared = db.read_now(lambda c: offers.get_on(c, "plus-5-30d"))
    assert shared.label == "Plus · 5 人拼车"
    assert shared.exclusive is False
    assert shared.vehicle == 5


def test_the_default_length_is_thirty_days(db):
    """PRD Q47：商品页默认只露 30 天，7/90 折叠。"""
    assert offers.DEFAULT_DAYS == 30
    assert db.read_now(lambda c: offers.get_on(c, "plus-3-30d")) is not None


def test_an_unlisted_offer_cannot_be_bought(db):
    db.write_now(lambda c: c.execute(
        "UPDATE offers SET listed=0 WHERE offer_id='plus-3-30d'"))
    assert db.read_now(lambda c: offers.get_on(c, "plus-3-30d")) is None
    assert "plus-3-30d" not in {o.offer_id for o in db.read_now(offers.listed_on)}


def test_prices_read_cleanly_in_yuan():
    hundred = offers.Offer("x", "plus", 5, 30, 3100)
    assert hundred.yuan == "¥31"
    odd = offers.Offer("x", "plus", 5, 30, 3150)
    assert odd.yuan == "¥31.50"
