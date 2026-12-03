"""Settlement owns renewal arithmetic and state transition in one DB transaction."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import threading

import pytest
from utils import store

NOW = 1_800_000_000


@pytest.fixture(autouse=True)
def settlement_clock(monkeypatch):
    # These arithmetic/CAS tests create fresh orders at their settlement clock.
    # Late-payment capacity recovery has its own explicit TTL/race coverage.
    monkeypatch.setattr(store.time, 'time', lambda: NOW)


def order(oid, plan='plus-shared-1m', email='buyer@example.test'):
    store.create_order(oid, email, plan, '39', status='pending')


def test_repeat_settlement_does_not_extend_expiry(db):
    order('one')
    assert store.settle_order('one', now=NOW)
    expiry = store.get_order('one')['expires_at']
    assert expiry == NOW + 30 * 86400
    assert not store.settle_order('one', now=NOW + 500)
    assert store.get_order('one')['expires_at'] == expiry


def test_renewal_stacks_only_same_tier_and_owner(db):
    order('prior')
    store.activate_order('prior', NOW + 10 * 86400)
    order('other-owner', email='other@example.test')
    store.activate_order('other-owner', NOW + 100 * 86400)
    order('other-tier', plan='pro-shared-1m')
    store.activate_order('other-tier', NOW + 200 * 86400)
    order('new')
    assert store.settle_order('new', now=NOW)
    assert store.get_order('new')['expires_at'] == NOW + 40 * 86400


def test_concurrent_connections_stack_without_process_lock(db, monkeypatch):
    for oid in ('one', 'two'):
        order(oid)
    # Independent workers do not share a Python mutex. SQLite must serialize.
    monkeypatch.setattr(store, '_WRITE_LOCK', nullcontext())
    barrier = threading.Barrier(2)

    def settle(oid):
        barrier.wait(timeout=5)
        return store.settle_order(oid, now=NOW)

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert list(executor.map(settle, ('one', 'two'))) == [True, True]
    assert sorted(store.get_order(oid)['expires_at'] for oid in ('one', 'two')) == [
        NOW + 30 * 86400, NOW + 60 * 86400]


def test_write_failure_is_explicit_and_rolls_back(db, caplog):
    order('one')
    with store._connect() as conn:
        conn.execute("CREATE TRIGGER reject_paid BEFORE UPDATE ON orders BEGIN SELECT RAISE(ABORT, 'private-diagnostic'); END")
    with pytest.raises(store.StoreError):
        store.settle_order('one', now=NOW)
    assert store.get_order('one')['status'] == 'pending'
    assert store.get_order('one')['expires_at'] is None
    assert 'private-diagnostic' not in caplog.text


def test_connection_failure_is_explicit(db, monkeypatch):
    def fail():
        raise sqlite3.OperationalError('private-diagnostic')
    monkeypatch.setattr(store, '_connect', fail)
    with pytest.raises(store.StoreError):
        store.settle_order('one', now=NOW)


def test_unknown_and_delisted_orders_do_not_gain_entitlement(db):
    order('delisted', plan='removed-plan')
    assert not store.settle_order('unknown', now=NOW)
    assert not store.settle_order('delisted', now=NOW)
    assert store.get_order('delisted')['status'] == 'pending'


@pytest.mark.parametrize('strict', [False, True])
def test_order_read_failure_is_anonymous_and_distinguishable(db, monkeypatch, caplog, strict):
    def fail():
        raise sqlite3.OperationalError('private-order-diagnostic')
    monkeypatch.setattr(store, '_connect', fail)
    if strict:
        with pytest.raises(store.StoreError, match='Order lookup unavailable'):
            store.get_order('one', strict=True)
    else:
        assert store.get_order('one') is None
    assert 'private-order-diagnostic' not in caplog.text


def test_strict_lookup_distinguishes_absent_from_unavailable(db):
    assert store.get_order('absent', strict=True) is None


# ------------------------------------------------------------------ 状态流转
#
# 退款与对账都要改订单状态，而它们都不是「读一次、写一次」能写对的地方：
# 运营者的两次点击、对账与回调同时处理同一张单，都属于正常流量而不是异常。

def test_refund_claim_is_atomic_and_only_from_a_paid_order(db):
    order('one')
    assert store.claim_order_refund('one') is False          # 未付款不能退
    assert store.get_order('one')['status'] == 'pending'

    store.activate_order('one', NOW + 86400)
    assert store.claim_order_refund('one') is True
    assert store.get_order('one')['status'] == 'refunding'
    assert store.claim_order_refund('one') is False          # 同一张单只能有一笔在途退款
    assert store.claim_order_refund('absent') is False


def test_refund_resolution_restores_or_finalises(db):
    order('one')
    store.activate_order('one', NOW + 86400)
    store.claim_order_refund('one')
    assert store.resolve_order_refund('one', refunded=False) is True
    assert store.get_order('one')['status'] == 'paid'
    assert store.get_order('one')['expires_at'] == NOW + 86400   # 权益原样还回

    assert store.claim_order_refund('one') is True
    assert store.resolve_order_refund('one', refunded=True) is True
    assert store.get_order('one')['status'] == 'refunded'
    # 终态：既不能再退，也不能被重复结算
    assert store.claim_order_refund('one') is False
    assert store.settle_order('one', now=NOW) is False


def test_refunding_suspends_the_entitlement_before_the_money_is_confirmed(db):
    order('one')
    store.activate_order('one', NOW + 86400)
    from utils import entitlements
    assert entitlements.active_orders('buyer@example.test', NOW)  # 有效
    store.claim_order_refund('one')
    # 认领即停：宁可少服务一会儿，也不能出现「钱退了、套餐还在」
    assert entitlements.active_orders('buyer@example.test', NOW) == []


def test_reopen_is_a_cas_from_terminal_states_only(db):
    """重开已作废的单是「渠道证明收到钱」之后的手工动作，不是通用开关。"""
    order('one')
    assert store.reopen_order('one') is False          # pending 不需要重开
    assert store.get_order('one')['status'] == 'pending'

    store.expire_order('one')
    assert store.get_order('one')['status'] == 'expired'
    assert store.reopen_order('one') is True
    assert store.get_order('one')['status'] == 'pending'

    store.update_order_status('one', 'failed')
    assert store.reopen_order('one') is True
    store.settle_order('one', now=NOW)
    assert store.reopen_order('one') is False          # 已付款的单不能被重开
    assert store.get_order('one')['status'] == 'paid'


def test_closed_order_scan_is_a_bounded_recent_window(db):
    for status in ('expired', 'failed', 'paid', 'pending'):
        order(f'ord_{status}')
        if status != 'pending':
            store.update_order_status(f'ord_{status}', status)
    with store._connect() as conn:
        conn.execute("UPDATE orders SET updated_at=? WHERE order_id='ord_expired'", (NOW - 60,))
        conn.execute("UPDATE orders SET updated_at=? WHERE order_id='ord_failed'", (NOW - 30 * 86400,))

    assert [o['order_id'] for o in store.list_closed_orders(NOW - 7 * 86400)] == ['ord_expired']
    assert [o['order_id'] for o in store.list_closed_orders(NOW - 60 * 86400)] == \
        ['ord_failed', 'ord_expired']


def test_expiry_never_overwrites_a_settled_payment(db):
    order('one')
    assert store.expire_order('one') is True
    assert store.get_order('one')['status'] == 'expired'

    order('two')
    store.activate_order('two', NOW + 86400)
    assert store.expire_order('two') is False
    assert store.get_order('two')['status'] == 'paid'
    assert store.get_order('two')['expires_at'] == NOW + 86400


def test_order_transition_storage_failure_is_explicit(db, monkeypatch):
    order('one')
    store.activate_order('one', NOW + 86400)

    def fail():
        raise sqlite3.OperationalError('private-diagnostic')

    monkeypatch.setattr(store, '_connect', fail)
    for call in (lambda: store.claim_order_refund('one'),
                 lambda: store.expire_order('one'),
                 lambda: store.resolve_order_refund('one', refunded=True)):
        with pytest.raises(store.StoreError):
            call()


def test_pending_order_scan_is_oldest_first_bounded_and_strict(db, monkeypatch):
    for index in range(3):
        order(f'ord_{index}')
    store.activate_order('ord_0', NOW + 86400)
    with store._connect() as conn:
        for index in range(3):
            conn.execute("UPDATE orders SET created_at=? WHERE order_id=?",
                         (NOW - 100 + index, f'ord_{index}'))

    assert [o['order_id'] for o in store.list_pending_orders()] == ['ord_1', 'ord_2']
    assert [o['order_id'] for o in store.list_pending_orders(limit=1)] == ['ord_1']

    def fail():
        raise sqlite3.OperationalError('private-diagnostic')

    monkeypatch.setattr(store, '_connect', fail)
    # 读不到订单表 == 空队列 != 空队列
    assert store.list_pending_orders() == []
    with pytest.raises(store.StoreError):
        store.list_pending_orders(strict=True)


def test_concurrent_settlement_of_the_same_order_extends_it_once(db, monkeypatch):
    """回调与对账可能同时结算同一张单：只能有一方成功地延长有效期。

    这条不变量是 ``settle_order`` 的存在理由（单事务 ``BEGIN IMMEDIATE`` +
    ``WHERE status='pending'``）。这里把它固定下来，而不是假设它成立。
    """
    order('one')
    monkeypatch.setattr(store, '_WRITE_LOCK', nullcontext())
    barrier = threading.Barrier(4)

    def settle(_):
        barrier.wait(timeout=10)
        return store.settle_order('one', now=NOW)

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(settle, range(4)))

    assert results.count(True) == 1
    fresh = store.get_order('one')
    assert fresh['status'] == 'paid'
    assert fresh['expires_at'] == NOW + 30 * 86400
