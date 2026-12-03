"""A2 验收单测：_eligible_on 改写 + public_seats 容量。

场景：
1. 无 account_serving_sites 行 → fallback 到 purpose<>'off'
2. 有 site='public' 行 → 只返回该号；site='commercial' 不返回
3. capacity_on：public_seats=6 显示 6 个席位
4. capacity_on：无 account_serving_sites 行 → 回落 SEATS_PER_ACCOUNT
5. acquire_on：public_seats=2，第 3 次 acquire SoldOut，第 2 次成功
"""
import pytest

from carpool import clock
from carpool import public_benefit as pb
from carpool.public_benefit import _eligible_on
from carpool.errors import SoldOut
from tests.conftest import add_public_account


def _add_site(db, account_id, site, public_seats=3, at=None):
    stamp = at or clock.now()
    db.write_now(lambda c: c.execute(
        "INSERT INTO account_serving_sites(account_id,site,configured_at,public_seats)"
        " VALUES (?,?,?,?)",
        (account_id, site, stamp, public_seats),
    ))


def _visitor(db, at):
    return db.write_now(lambda c: pb.create_visitor_on(c, at))


# ── 场景 1 ────────────────────────────────────────────────────────────────────

def test_eligible_on_fallback_when_no_sites(db, at):
    with clock.frozen(at):
        add_public_account(db, 'acc-on', tier='plus', at=at)
        add_public_account(db, 'acc-off', tier='plus', purpose='off', at=at)
        result = db.read_now(lambda c: _eligible_on(c, at))
    ids = {r['account_id'] for r in result}
    assert 'acc-on' in ids
    assert 'acc-off' not in ids


# ── 场景 2 ────────────────────────────────────────────────────────────────────

def test_eligible_on_only_returns_public_site(db, at):
    with clock.frozen(at):
        add_public_account(db, 'pub-acc', tier='plus', at=at)
        add_public_account(db, 'com-acc', tier='plus', at=at)
        _add_site(db, 'pub-acc', 'public', at=at)
        _add_site(db, 'com-acc', 'commercial', at=at)
        result = db.read_now(lambda c: _eligible_on(c, at))
    ids = {r['account_id'] for r in result}
    assert 'pub-acc' in ids
    assert 'com-acc' not in ids


# ── 场景 3 ────────────────────────────────────────────────────────────────────

def test_capacity_on_reads_public_seats(db, at):
    with clock.frozen(at):
        add_public_account(db, 'cap6', tier='plus', at=at)
        _add_site(db, 'cap6', 'public', public_seats=6, at=at)
        cap = db.read_now(lambda c: pb.capacity_on(c, at))
    assert cap['plus']['total'] == 6
    assert cap['plus']['free'] == 6


# ── 场景 4 ────────────────────────────────────────────────────────────────────

def test_capacity_on_fallback_to_constant(db, at):
    with clock.frozen(at):
        add_public_account(db, 'fallback-acc', tier='plus', at=at)
        cap = db.read_now(lambda c: pb.capacity_on(c, at))
    assert cap['plus']['total'] == pb.SEATS_PER_ACCOUNT
    assert cap['plus']['free'] == pb.SEATS_PER_ACCOUNT


# ── 场景 5 ────────────────────────────────────────────────────────────────────

def test_acquire_on_respects_public_seats(db, at):
    with clock.frozen(at):
        add_public_account(db, 'seat2-acc', tier='plus', at=at)
        _add_site(db, 'seat2-acc', 'public', public_seats=2, at=at)
        v1 = _visitor(db, at)
        v2 = _visitor(db, at)
        v3 = _visitor(db, at)
        l1 = db.write_now(lambda c: pb.acquire_on(c, v1, 'plus', at, queue_enabled=False))
        l2 = db.write_now(lambda c: pb.acquire_on(c, v2, 'plus', at, queue_enabled=False))
        assert l1.account_id == 'seat2-acc'
        assert l2.account_id == 'seat2-acc'
        with pytest.raises(SoldOut):
            db.write_now(lambda c: pb.acquire_on(c, v3, 'plus', at, queue_enabled=False))
