"""对账兜底：渠道主动查询是第二个真相源，但它绝不能变成绕过校验的旁路。

回调会丢、会延迟、会重复。只依赖回调的代价是：用户付了钱、订单永远停在 ``pending``、
套餐永远不开，而且没有任何人会发现。本文件固定补齐之后的行为：

  1. 渠道说已付款 → 走**既有**的服务端校验与结算路径（金额 / 币种 / 流水号逐个比对），
     并且只有这一条路能把订单变成 ``paid``；
  2. 渠道说未付款、且单已超时 → 原子作废（``pending -> expired``）；扫描期间被回调
     结算掉的单**不会**被改写作废；
  3. 查不到 / 查不动 / 回答看不懂 → 订单保持原样（「未知」不是「未付款」）；
  4. 异常（渠道说付了但金额或币种对不上）→ 不结算、不作废，记审计 + 告警日志；
  5. 与回调并发处理同一张单 → 只延长一次有效期、只认领一次渠道流水号。
"""

from dataclasses import dataclass
import threading
import time
from contextlib import nullcontext

import pytest
from test_memory_fixture_support import prepared_memory_off

from utils import audit, configs, payment, store
from utils import payment_reconcile as reconcile

from gateway import saas

NOW = 1_800_000_000


# --------------------------------------------------------------------------- 夹具

@pytest.fixture
def audit_db(tmp_path, monkeypatch):
    """审计落盘指向 per-test 文件，避免用例之间互相看到记录。"""
    path = tmp_path / "audit.db"
    monkeypatch.setattr(configs, "audit_db_path", str(path))
    monkeypatch.setattr(audit, "_initialized_paths", set())
    return path


@pytest.fixture(autouse=True)
def reconcile_config(monkeypatch):
    """固定对账参数：用例自己用 ``created_at`` 控制订单年龄。"""
    monkeypatch.setattr(time, "time", lambda: NOW)
    monkeypatch.setattr(configs, "payment_reconcile_grace_seconds", 0)
    monkeypatch.setattr(configs, "payment_reconcile_batch", 50)
    monkeypatch.setattr(configs, "order_pending_ttl", 1800)


class Channel:
    """可编程的渠道替身：只回答 ``query``，``verify`` 不参与本文件的任何断言。"""

    name = "epay"
    is_mock = False

    def __init__(self, answer=None, error=None):
        self.answer = payment.ProviderQuery(payment.QUERY_UNKNOWN) if answer is None else answer
        self.error = error
        self.queried = []

    def query(self, order):
        self.queried.append(order.get("order_id"))
        if self.error:
            raise self.error
        return self.answer(order) if callable(self.answer) else self.answer


@dataclass(frozen=True)
class TimedCallback(payment.ProviderCallback):
    paid_at: int | None = NOW
    time_source: str = "provider_query"


def paid(order_id, amount="99", currency="CNY", txn="txn-1", method="alipay", provider="epay",
         *, paid_at=NOW, time_source="provider_query"):
    return payment.ProviderQuery(payment.QUERY_PAID, TimedCallback(
        order_id=order_id, transaction_id=txn, amount=amount, currency=currency,
        provider=provider, method=method, paid_at=paid_at, time_source=time_source))


def make_order(order_id="ord_1", *, status="pending", amount="99", age=600,
               provider="epay", method="alipay", email="buyer@example.com",
               tier="plus-solo-1m"):
    store.create_order(order_id, email, tier, amount, status=status,
                       payment_provider=provider, payment_method=method, currency="CNY")
    with store._connect() as conn:
        conn.execute("UPDATE orders SET created_at=? WHERE order_id=?", (NOW - age, order_id))
    return store.get_order(order_id, strict=True)


def injected_fulfil(calls=None):
    """Trusted public-payment seam; never substitute arrival time for paid_at."""
    def _fulfil(order_id, *, receipt, now):
        assert isinstance(receipt, payment.VerifiedPaymentReceipt)
        assert receipt.order_id == order_id
        if calls is not None:
            calls.append(order_id)
        settled = store.settle_verified_payment(receipt, now=now)
        order = store.get_order(order_id, strict=True) or {}
        return {"settled": bool(settled), "paid": order.get("status") == "paid",
                "allocated": False, "reason": ""}
    return _fulfil


def legacy_manual_fulfil(order_id):
    """Legacy operator override remains outside this provider-wiring increment."""
    settled = store.settle_order(order_id, now=NOW)
    order = store.get_order(order_id, strict=True) or {}
    return {"settled": bool(settled), "paid": order.get("status") == "paid",
            "allocated": False, "reason": ""}


def trusted_receipt(order_id="ord_1"):
    return payment.VerifiedPaymentReceipt(
        order_id=order_id, provider="epay", transaction_id="txn-1",
        amount_minor=9900, currency="CNY", paid_at=NOW, time_source="provider_query")


def events(action):
    return [e for e in audit.recent() if e["action"] == action]


def run(monkeypatch, channel, **kwargs):
    monkeypatch.setattr(payment, "get_provider", lambda name=None: channel)
    return reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil(), **kwargs)


# ------------------------------------------------------------------- 查询结果契约

def test_query_contract_refuses_shapes_it_cannot_interpret():
    """契约外的查询结果没有任何证据价值：宁可当作「没查到」。"""
    channel = Channel()
    assert payment.accept_query(channel, payment.ProviderQuery("unknown")).state == "unknown"
    assert payment.accept_query(channel, payment.ProviderQuery("unpaid")).state == "unpaid"
    for bad in ("paid", "succeeded", "", None, "PAID "[:4]):
        with pytest.raises(payment.PaymentError) as exc:
            payment.accept_query(channel, payment.ProviderQuery(bad))
        assert exc.value.reason == "invalid_query"
    # 声称已付款却不带支付事实 → 拒绝（否则「已付款」三个字就能当结算依据）
    with pytest.raises(payment.PaymentError) as exc:
        payment.accept_query(channel, payment.ProviderQuery("paid"))
    assert exc.value.reason == "invalid_query"
    # 非本渠道的查询结果 → 拒绝
    with pytest.raises(payment.PaymentError) as exc:
        payment.accept_query(channel, paid("ord_1", provider="stripe"))
    assert exc.value.reason == "provider_mismatch"
    # 根本不是 ProviderQuery → 拒绝
    with pytest.raises(payment.PaymentError):
        payment.accept_query(channel, {"state": "paid"})


# --------------------------------------------------------------- 已付款 → 结算

def test_channel_confirmed_payment_settles_through_the_shared_path(db, audit_db, monkeypatch):
    order = make_order()
    calls = []
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(paid("ord_1")))
    summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil(calls))

    assert summary["confirmed"] == 1 and summary["settled"] == 1
    assert calls == ["ord_1"]
    fresh = store.get_order("ord_1", strict=True)
    assert fresh["status"] == "paid"
    assert fresh["expires_at"] == NOW + 30 * 86400
    assert order["status"] == "pending"

    settled = events("payment.settled")
    assert len(settled) == 1 and settled[0]["detail"]["source"] == "reconcile"
    assert settled[0]["subject"] == audit.subject_id("buyer@example.com")
    # 渠道流水号被记下（退款时要按它定位渠道侧单据）
    assert payment.settled_transaction("ord_1") == ("epay", "txn-1")


def test_real_settlement_path_is_reused_not_reimplemented(db, audit_db, monkeypatch):
    """默认 ``fulfil`` 就是 ``gateway.saas._fulfil_order``：结算逻辑全项目只有一份。"""
    make_order()
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(paid("ord_1")))
    summary = reconcile.reconcile_pending_orders(now=NOW)  # 不注入，走真实结算路径

    assert summary["settled"] == 1
    fresh = store.get_order("ord_1", strict=True)
    assert fresh["status"] == "paid"
    assert fresh["verified_paid_at"] == NOW
    assert fresh["expires_at"] == NOW + 30 * 86400
    assert store.get_payment_receipt("epay", "txn-1")["time_source"] == "provider_query"
    # 没有 user_auth 行 → 分配失败（no_seed）也要留下可检索的审计，但付款事实成立
    assert [e for e in audit.recent() if e["action"] == "payment.awaiting_allocation"]
    assert saas._fulfil_order("ord_1", receipt=trusted_receipt(), now=NOW)["paid"] is True


def test_repeat_scan_does_not_settle_or_extend_twice(db, audit_db, monkeypatch):
    make_order()
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(paid("ord_1")))
    reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())
    expiry = store.get_order("ord_1", strict=True)["expires_at"]

    second = reconcile.reconcile_pending_orders(now=NOW + 300, fulfil=injected_fulfil())

    assert second["checked"] == 0  # 已经不是 pending，不再进扫描集合
    assert store.get_order("ord_1", strict=True)["expires_at"] == expiry
    assert len(events("payment.settled")) == 1


# --------------------------------------------------------------- 异常必须显性

@pytest.mark.parametrize("amount,currency", [("98", "CNY"), ("100", "CNY"), ("99", "USD")])
def test_channel_payment_that_does_not_match_the_order_is_an_anomaly(db, audit_db, monkeypatch, amount, currency):
    make_order()
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(
        paid("ord_1", amount=amount, currency=currency)))
    summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())

    assert summary["anomaly"] == 1 and summary["settled"] == 0
    fresh = store.get_order("ord_1", strict=True)
    assert fresh["status"] == "pending" and fresh["expires_at"] is None
    anomaly = events("payment.reconcile_anomaly")
    assert len(anomaly) == 1 and anomaly[0]["ok"] is False
    assert anomaly[0]["detail"]["source"] == "reconcile"
    assert events("payment.settled") == []


def test_channel_payment_for_another_channel_is_an_anomaly(db, audit_db, monkeypatch):
    """订单快照说是易支付，查询结果却自称 Stripe：渠道错乱，不结算。"""
    make_order()
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(
        paid("ord_1", provider="stripe")))
    summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())
    assert summary["anomaly"] == 1
    assert store.get_order("ord_1", strict=True)["status"] == "pending"


def test_replayed_transaction_cannot_settle_a_second_order(db, audit_db, monkeypatch):
    """同一渠道流水号出现在两张单上 —— 第二个必须被拒，且不落权益。"""
    make_order("ord_a", age=600)
    make_order("ord_b", age=600, email="other@example.com")
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(
        lambda order: paid(order["order_id"], txn="txn-shared")))
    first = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())
    assert first["settled"] == 1

    # 第二张单也被渠道指向同一个流水号
    second = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())

    assert second["anomaly"] == 1
    assert sorted(store.get_order(o, strict=True)["status"] for o in ("ord_a", "ord_b")) == \
        ["paid", "pending"]


# --------------------------------------------------------- 未知 ≠ 未付款

def test_unknown_answer_leaves_the_order_pending(db, audit_db, monkeypatch):
    make_order(age=9000)  # 早已超过 TTL
    channel = Channel()
    monkeypatch.setattr(payment, "get_provider", lambda name=None: channel)
    summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())

    assert summary["unknown"] == 1 and summary["expired"] == 0
    assert channel.queried == ["ord_1"]
    assert store.get_order("ord_1", strict=True)["status"] == "pending"
    assert events("payment.order_expired") == []


def test_query_failure_is_counted_and_never_expires_the_order(db, audit_db, monkeypatch, caplog):
    make_order(age=9000)
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(
        error=RuntimeError("channel exploded: private-diagnostic")))
    summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())

    assert summary["errors"] == 1 and summary["expired"] == 0
    assert store.get_order("ord_1", strict=True)["status"] == "pending"
    # 渠道异常原文不进日志（可能含回包与凭据）
    assert "private-diagnostic" not in caplog.text


def test_malformed_provider_answer_is_an_anomaly_not_a_settlement(db, audit_db, monkeypatch):
    make_order()
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(
        payment.ProviderQuery("paid")))  # 声称已付款但没有支付事实
    summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())
    assert summary["anomaly"] == 1
    assert store.get_order("ord_1", strict=True)["status"] == "pending"


# ------------------------------------------------------------- 未付款 → 作废

def test_unpaid_past_ttl_is_expired(db, audit_db, monkeypatch):
    make_order(age=1801)
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(
        payment.ProviderQuery(payment.QUERY_UNPAID)))
    summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())

    assert summary["expired"] == 1
    assert store.get_order("ord_1", strict=True)["status"] == "expired"
    expired = events("payment.order_expired")
    assert len(expired) == 1 and expired[0]["detail"]["order_id"] == "ord_1"


def test_unpaid_within_ttl_stays_pending(db, audit_db, monkeypatch):
    make_order(age=1800)  # 恰好到 TTL，未超过
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(
        payment.ProviderQuery(payment.QUERY_UNPAID)))
    summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())

    assert summary["unpaid"] == 1 and summary["expired"] == 0
    assert store.get_order("ord_1", strict=True)["status"] == "pending"


def test_expiry_never_overwrites_a_payment_that_landed_during_the_scan(db, audit_db, monkeypatch):
    """扫描期间回调把这单结算掉了：作废必须是比较并交换，抢不过就放弃。

    无条件的 UPDATE 会在这里把一张**已经收到钱**的单改写成 expired，
    用户的套餐凭空消失 —— 这正是并发下最容易写错的一行。
    """
    # A late paid callback now reclaims a real seat before granting rights.
    store.upsert_account('late-settlement-account', plan_type='plus', status='healthy')
    prepared_memory_off('late-settlement-account', now=NOW)
    make_order(age=9000)

    def settle_then_answer_unpaid(order):
        store.settle_verified_payment(trusted_receipt(order["order_id"]), now=NOW)
        return payment.ProviderQuery(payment.QUERY_UNPAID)

    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(settle_then_answer_unpaid))
    summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())

    assert summary["expired"] == 0 and summary["skipped"] == 1
    fresh = store.get_order("ord_1", strict=True)
    assert fresh["status"] == "paid" and fresh["expires_at"] == NOW + 30 * 86400


# ------------------------------------------------------- 不满足前提的订单

def test_fresh_orders_are_left_alone_until_the_grace_period_passes(db, audit_db, monkeypatch):
    """刚建的单回调还在路上：这一轮根本不查，免得把「还没付」误当结论。"""
    make_order(age=5)
    monkeypatch.setattr(configs, "payment_reconcile_grace_seconds", 300)
    channel = Channel(payment.ProviderQuery(payment.QUERY_UNPAID))
    monkeypatch.setattr(payment, "get_provider", lambda name=None: channel)
    summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())

    assert summary["checked"] == 0 and summary["skipped"] == 1
    assert channel.queried == []
    assert store.get_order("ord_1", strict=True)["status"] == "pending"


def test_orders_without_a_channel_snapshot_are_never_guessed(db, audit_db, monkeypatch):
    """历史订单没有渠道快照：查不了就不查 —— 更不能默认用当前渠道去查。"""
    make_order(age=9000, provider="", method="")
    channel = Channel(paid("ord_1"))
    monkeypatch.setattr(payment, "get_provider", lambda name=None: channel)
    summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())

    assert summary["checked"] == 0 and summary["skipped"] == 1
    assert channel.queried == []
    assert store.get_order("ord_1", strict=True)["status"] == "pending"


def test_mock_channel_is_never_queried(db, audit_db, monkeypatch):
    make_order(age=9000, provider="mock", method="")

    class Mock:
        name, is_mock = "mock", True

        def query(self, order):  # pragma: no cover - 不该被调用
            raise AssertionError("mock must not be queried")

    monkeypatch.setattr(payment, "get_provider", lambda name=None: Mock())
    summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())
    assert summary["checked"] == 0 and summary["skipped"] == 1


def test_scan_failure_is_reported_instead_of_looking_like_an_empty_queue(db, audit_db, monkeypatch):
    def boom(**kwargs):
        raise store.StoreError("db down")

    monkeypatch.setattr(store, "list_pending_orders", boom)
    summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())

    assert summary["errors"] == 1
    run_audit = events("payment.reconcile_run")
    assert len(run_audit) == 1 and run_audit[0]["ok"] is False


def test_batch_limit_bounds_one_round(db, audit_db, monkeypatch):
    for index in range(5):
        make_order(f"ord_{index}", age=600 + index)
    monkeypatch.setattr(configs, "payment_reconcile_batch", 2)
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(
        payment.ProviderQuery(payment.QUERY_UNKNOWN)))
    summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())
    assert summary["checked"] == 2


def test_settlement_failure_keeps_the_order_pending_and_is_counted(db, audit_db, monkeypatch):
    make_order()
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(paid("ord_1")))

    def failing_fulfil(order_id, *, receipt, now):
        raise store.StoreError("settle unavailable")

    summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=failing_fulfil)
    assert summary["errors"] == 1 and summary["settled"] == 0
    assert store.get_order("ord_1", strict=True)["status"] == "pending"


def test_paid_order_snapshot_remains_payable_after_catalog_delisting(db, audit_db, monkeypatch):
    make_order()
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(paid("ord_1")))
    monkeypatch.setattr(reconcile.plans, "plan_detail", lambda plan: None)
    closed = []
    summary = reconcile.reconcile_pending_orders(
        now=NOW, fulfil=injected_fulfil(), close_unfulfillable=lambda oid: closed.append(oid) or True)
    assert closed == [] and summary["settled"] == 1 and summary["anomaly"] == 0
    assert store.get_order("ord_1")["expires_at"] == NOW + 30 * 86400
    assert store.get_payment_receipt("epay", "txn-1")["paid_at"] == NOW
    assert events("payment.unfulfillable") == []


def test_paid_order_without_snapshot_is_not_given_guessed_entitlement(db, audit_db, monkeypatch):
    make_order(tier="removed-plan")
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(paid("ord_1")))
    summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())
    assert summary["anomaly"] == 1 and summary["settled"] == 0
    assert store.get_order("ord_1")["expires_at"] is None
    assert store.get_payment_receipt("epay", "txn-1") is None


def test_channel_money_without_payment_time_is_retained_without_access(db, audit_db, monkeypatch):
    make_order()
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(
        paid("ord_1", paid_at=None, time_source="")))
    summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())
    assert summary["confirmed"] == 1 and summary["settled"] == 1
    order = store.get_order("ord_1")
    assert order["status"] == "paid" and order["expires_at"] is None
    assert order["verified_paid_at"] is None
    assert store.get_payment_receipt("epay", "txn-1")["payment_status"] == "pending_time_verification"


# ------------------------------------------------------------------ 并发

def test_reconcile_and_callback_racing_the_same_order_settle_it_once(db, audit_db, monkeypatch):
    """对账与回调同时处理一张单：只延长一次有效期，只认领一次渠道流水号。

    验证真实收据事务的唯一款项、单次延长和重放保护，不使用旧本地时间结算。
    """
    make_order(age=600)
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(paid("ord_1")))
    monkeypatch.setattr(store, "_WRITE_LOCK", nullcontext())
    barrier = threading.Barrier(2)
    outcomes = {}

    def via_reconcile():
        barrier.wait(timeout=10)
        try:
            outcomes["reconcile"] = reconcile.reconcile_pending_orders(
                now=NOW, fulfil=injected_fulfil())["settled"]
        except Exception as exc:  # pragma: no cover - 失败时把原因带出去
            outcomes["reconcile"] = f"error:{type(exc).__name__}"

    def via_callback():
        barrier.wait(timeout=10)
        try:
            channel = Channel(paid("ord_1"))
            callback = channel.query(store.get_order("ord_1", strict=True)).callback
            payment.validate_callback(channel, callback)
            store.settle_verified_payment(trusted_receipt(), now=NOW)
            outcomes["callback"] = "settled"
        except Exception as exc:  # pragma: no cover
            outcomes["callback"] = f"error:{type(exc).__name__}"

    threads = [threading.Thread(target=via_reconcile), threading.Thread(target=via_callback)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    fresh = store.get_order("ord_1", strict=True)
    assert fresh["status"] == "paid"
    assert outcomes.get("callback") == "settled"
    # 两条路径都走完了，但有效期只叠加了一次（30 天），不是两次
    assert fresh["expires_at"] == NOW + 30 * 86400
    # 且恰好有一方完成了状态流转
    assert outcomes.get("reconcile") in (0, 1)
    # 同一笔支付只绑定了这一张单
    assert payment.settled_transaction("ord_1") == ("epay", "txn-1")
    assert store.get_payment_receipt("epay", "txn-1")["paid_at"] == NOW


def test_anomalies_are_logged_every_round_but_recorded_once(db, audit_db, monkeypatch):
    """一张卡住的异常单一天能跑 288 轮：日志照写，审计只记第一条。"""
    make_order()
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(
        paid("ord_1", amount="1")))  # 金额永远对不上
    for _ in range(3):
        summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())
        assert summary["anomaly"] == 1

    assert len(events("payment.reconcile_anomaly")) == 1


# ------------------------------------------------- 作废之后才收到的钱

def test_a_payment_that_arrives_after_the_order_was_closed_is_raised_not_swallowed(db, audit_db, monkeypatch):
    """作废依据的是查询那一刻的快照；用户完全可能在之后才付款。

    这类单的回调会因为订单已是终态被拒 —— 钱收了、服务没开。对账必须把它**喊出来**
    （审计 + 告警日志），让人在渠道后台核实后用补单入口救回；自动结算会削弱终态语义，
    自动忽略则等于把用户的钱吞掉。
    """
    make_order(age=9000, status="expired")
    with store._connect() as conn:  # 让「最近作废」的窗口覆盖到它
        conn.execute("UPDATE orders SET updated_at=? WHERE order_id='ord_1'", (NOW - 3600,))
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(paid("ord_1")))
    summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())

    assert summary["anomaly"] == 1 and summary["settled"] == 0
    alerts = events("payment.reconcile_anomaly")
    assert len(alerts) == 1 and alerts[0]["detail"]["reason"] == "paid_but_closed"
    # 订单状态不变：不自动结算，也不自动作废更多
    assert store.get_order("ord_1", strict=True)["status"] == "expired"


def test_closed_orders_are_only_rechecked_within_the_lookback_window(db, audit_db, monkeypatch):
    make_order(age=9000, status="expired")
    with store._connect() as conn:
        conn.execute("UPDATE orders SET updated_at=? WHERE order_id='ord_1'",
                     (NOW - 30 * 86400,))
    channel = Channel(paid("ord_1"))
    monkeypatch.setattr(payment, "get_provider", lambda name=None: channel)
    summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())

    assert summary["anomaly"] == 0 and channel.queried == []


def test_manual_fulfil_can_reopen_a_closed_order_with_a_channel_confirmed_payment(db, audit_db, monkeypatch):
    """作废之后到账的钱要有救回的路，否则运营者只能去改库。"""
    # A late paid callback now reclaims a real seat before granting rights.
    store.upsert_account('late-settlement-account', plan_type='plus', status='healthy')
    prepared_memory_off('late-settlement-account', now=NOW)
    make_order(age=9000, status="expired")
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(paid("ord_1")))
    result = reconcile.manual_fulfil("ord_1", operator_confirmed=True, fulfil=legacy_manual_fulfil)

    assert result["status"] == "settled" and result["verified"] is True
    assert store.get_order("ord_1", strict=True)["status"] == "paid"
    assert store.get_order("ord_1", strict=True)["expires_at"] == NOW + 30 * 86400
    reopened = events("payment.order_reopened")
    assert len(reopened) == 1 and reopened[0]["detail"]["reason"] == "channel_verified"
    assert events("payment.manual_fulfil")


def test_manual_fulfil_cannot_reopen_a_closed_order_without_channel_proof(db, audit_db, monkeypatch):
    """运营者的确认单独不足以推翻终态 —— 否则补单就是「作废单变免费套餐」的开关。"""
    make_order(age=9000, status="expired")
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel())  # 渠道查不动
    result = reconcile.manual_fulfil("ord_1", operator_confirmed=True, fulfil=legacy_manual_fulfil)

    assert result["status"] == "refused" and result["reason"] == "channel_unverified"
    assert store.get_order("ord_1", strict=True)["status"] == "expired"
    assert events("payment.order_reopened") == []


def test_manual_fulfil_restores_the_closed_state_when_the_channel_payment_mismatches(db, audit_db, monkeypatch):
    """重开只是为了让校验跑得起来；校验不过就必须原样退回终态，不能留下一个待结算的口子。"""
    make_order(age=9000, status="expired", amount="99")
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(paid("ord_1", amount="1")))
    result = reconcile.manual_fulfil("ord_1", operator_confirmed=True, fulfil=legacy_manual_fulfil)

    assert result["status"] == "refused" and result["reason"] == "amount_mismatch"
    fresh = store.get_order("ord_1", strict=True)
    assert fresh["status"] == "expired" and fresh["expires_at"] is None
    assert events("payment.order_reopened") == []
    anomaly = events("payment.reconcile_anomaly")
    assert len(anomaly) == 1 and anomaly[0]["detail"]["source"] == "manual"


def test_summary_audit_is_written_only_when_something_happened(db, audit_db, monkeypatch):
    """5 分钟一轮的静默运行不该把审计库淹掉；但真发生了处置必须留痕。"""
    make_order(age=600)
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel())
    reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())
    assert events("payment.reconcile_run") == []

    make_order("ord_2", age=9000)
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(
        payment.ProviderQuery(payment.QUERY_UNPAID)))
    reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())
    runs = events("payment.reconcile_run")
    assert len(runs) == 1 and "expired=1" in runs[0]["detail"]["outcome"]


def test_created_at_is_read_from_the_order_not_assumed(db, audit_db, monkeypatch):
    """年龄算不出时**不能**猜：猜错会把一张可能刚付过钱的单直接作废。"""
    make_order(age=1)
    with store._connect() as conn:
        conn.execute("UPDATE orders SET created_at=NULL WHERE order_id='ord_1'")
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(
        payment.ProviderQuery(payment.QUERY_UNPAID)))
    summary = reconcile.reconcile_pending_orders(now=NOW, fulfil=injected_fulfil())

    assert summary["skipped"] == 1 and summary["expired"] == 0
    assert store.get_order("ord_1", strict=True)["status"] == "pending"


def test_scheduler_registration_respects_the_configuration_switch(monkeypatch):
    monkeypatch.setattr(configs, "payment_reconcile_enabled", False)
    assert reconcile.register_scheduler_job() is False


def test_scheduler_registration_wires_the_job_onto_the_shared_scheduler(monkeypatch):
    """与号池刷新、seed 到期回收共用同一个 scheduler，不另起线程池。"""
    from api.chat2api import scheduler
    monkeypatch.setattr(configs, "payment_reconcile_enabled", True)
    monkeypatch.setattr(configs, "payment_reconcile_interval_seconds", 300)
    try:
        assert reconcile.register_scheduler_job() is True
        job = scheduler.get_job("payment_reconcile")
        assert job is not None and job.func is reconcile.reconcile_job
        assert job.trigger.interval.total_seconds() == 300
    finally:
        scheduler.remove_job("payment_reconcile")


def test_reconcile_job_never_raises_into_the_scheduler(monkeypatch):
    """定时任务的异常必须自己吞掉并记日志，否则调度器会把任务摘掉。"""
    def boom(*args, **kwargs):
        raise RuntimeError("scheduler entry failed")

    monkeypatch.setattr(reconcile, "reconcile_pending_orders", boom)
    assert reconcile.reconcile_job() == {}


# ------------------------------------------------------------------ 手工补单

def test_manual_fulfil_needs_an_explicit_confirmation(db, audit_db, monkeypatch):
    make_order()
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel())
    result = reconcile.manual_fulfil("ord_1")
    assert result["status"] == "refused" and result["reason"] == "confirmation_required"
    assert store.get_order("ord_1", strict=True)["status"] == "pending"
    assert events("payment.manual_fulfil") == []


def test_manual_fulfil_settles_and_marks_the_settlement_as_operator_asserted(db, audit_db, monkeypatch):
    """运营者的断言与渠道的断言必须在账目上分得开 —— 这正是人工改库做不到的。"""
    make_order()
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel())  # 渠道查不动
    result = reconcile.manual_fulfil("ord_1", operator_confirmed=True,
                                     fulfil=legacy_manual_fulfil)

    assert result["status"] == "settled" and result["verified"] is False
    assert result["reason"] == "operator_override"
    fresh = store.get_order("ord_1", strict=True)
    assert fresh["status"] == "paid" and fresh["expires_at"] == NOW + 30 * 86400
    recorded = events("payment.manual_fulfil")
    assert len(recorded) == 1
    assert recorded[0]["detail"]["reason"] == "operator_override"
    assert recorded[0]["detail"]["source"] == "manual"


def test_manual_fulfil_prefers_the_channel_when_the_channel_can_prove_payment(db, audit_db, monkeypatch):
    make_order()
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(paid("ord_1")))
    result = reconcile.manual_fulfil("ord_1", operator_confirmed=True, fulfil=legacy_manual_fulfil)

    assert result["status"] == "settled" and result["verified"] is True
    assert result["reason"] == "channel_verified"
    assert payment.settled_transaction("ord_1") == ("epay", "txn-1")


def test_manual_fulfil_is_blocked_when_the_channel_contradicts_the_operator(db, audit_db, monkeypatch):
    """渠道明确说没收到钱时，运营者的「我确认」不足以覆盖它。"""
    make_order()
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel(
        payment.ProviderQuery(payment.QUERY_UNPAID)))
    result = reconcile.manual_fulfil("ord_1", operator_confirmed=True, fulfil=legacy_manual_fulfil)

    assert result["status"] == "refused" and result["reason"] == "channel_unpaid"
    assert store.get_order("ord_1", strict=True)["status"] == "pending"


def test_manual_fulfil_refuses_orders_that_are_not_payable(db, audit_db, monkeypatch):
    make_order(status="paid")
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel())
    assert reconcile.manual_fulfil("ord_1", operator_confirmed=True)["reason"] == "already_paid"

    make_order("ord_2", tier="removed-plan")
    assert reconcile.manual_fulfil("ord_2", operator_confirmed=True)["reason"] == "plan_unavailable"
    assert reconcile.manual_fulfil("ord_missing", operator_confirmed=True)["reason"] == "unknown_order"
