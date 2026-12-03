"""退款：渠道确认退款完成才回收权益，退款失败必须把权益还回去。

在此之前退款只能人工改数据库：既不知道渠道侧到底退没退，也没有任何记录。本文件固定
补齐之后的行为：

  1. 全额退款成功 → 订单终态 ``refunded``、套餐立即失效、Seed 绑定冻结、审计成链；
  2. 渠道拒退 / 请求失败 → 订单回到 ``paid``、权益原样还给用户（不能既没退钱又停服务）；
  3. 渠道已受理未确认（``pending``）→ 停在 ``refunding``，既不改回 paid 也不算已退；
  4. 认领是原子的：并发两次点击只会有一次打到渠道，不会退两笔钱；
  5. 未付款 / 已退款 / 金额不可解析 / 渠道不可用 → 一律拒绝，绝不「猜一个金额退掉」；
  6. 只支持全额退款，渠道流水号优先取本地记录，取不到再问渠道。
"""

import threading
import time

import pytest

from utils import audit, configs, entitlements, payment, store
from utils import payment_refund as refund

NOW = int(time.time())
SSEED = "seed-refund-1"


# --------------------------------------------------------------------------- 夹具

@pytest.fixture
def audit_db(tmp_path, monkeypatch):
    path = tmp_path / "audit.db"
    monkeypatch.setattr(configs, "audit_db_path", str(path))
    monkeypatch.setattr(audit, "_initialized_paths", set())
    return path


class Channel:
    """可编程渠道替身：记录每一次退款请求的入参。"""

    name = "epay"
    is_mock = False

    def __init__(self, refund_result=None, error=None, query=None):
        self.result = refund_result if refund_result is not None else payment.ProviderRefund(
            payment.REFUND_SUCCEEDED, refund_id="refund-1")
        self.error = error
        self.query_result = query if query is not None else payment.ProviderQuery(payment.QUERY_UNKNOWN)
        self.refunds = []
        self.queries = []

    def query(self, order):
        self.queries.append(order.get("order_id"))
        return self.query_result

    def refund(self, order, transaction_id, amount):
        self.refunds.append({"order_id": order.get("order_id"),
                             "transaction_id": transaction_id, "amount": str(amount)})
        if self.error:
            raise self.error
        return self.result


def make_user(email="buyer@example.com", seed=SSEED, status="active"):
    store.upsert_user_auth(email, password_hash="synthetic", seed=seed, status=status)
    store.upsert_user(seed, plan_type="plus", status="active", current_account="")


def make_paid_order(order_id="ord_1", *, amount="99", email="buyer@example.com",
                    provider="epay", method="alipay", tier="plus-solo-1m", days=30):
    store.create_order(order_id, email, tier, amount, status="paid",
                       payment_provider=provider, payment_method=method, currency="CNY")
    with store._connect() as conn:
        conn.execute("UPDATE orders SET expires_at=? WHERE order_id=?",
                     (NOW + days * 86400, order_id))
    return store.get_order(order_id, strict=True)


def use_channel(monkeypatch, channel):
    monkeypatch.setattr(payment, "get_provider", lambda name=None: channel)
    return channel


def events(action):
    return [e for e in audit.recent() if e["action"] == action]


# --------------------------------------------------------------------- 成功路径

def test_successful_refund_revokes_entitlement_and_records_the_chain(db, audit_db, monkeypatch):
    make_user()
    make_paid_order()
    payment.record_settled_transaction("ord_1", payment.ProviderCallback(
        order_id="ord_1", transaction_id="txn-1", amount="99", currency="CNY",
        provider="epay", method="alipay"))
    channel = use_channel(monkeypatch, Channel())
    assert entitlements.effective_tier_for_email("buyer@example.com") == "plus"

    result = refund.refund_order("ord_1")

    assert result["status"] == "refunded" and result["refund_id"] == "refund-1"
    # 金额与渠道流水号都取自本地订单事实，不接受调用方传入
    assert channel.refunds == [{"order_id": "ord_1", "transaction_id": "txn-1", "amount": "99"}]
    assert store.get_order("ord_1", strict=True)["status"] == "refunded"
    # 套餐立刻失效（权益是算出来的：订单不再是 paid，套餐就没了）
    assert entitlements.effective_tier_for_email("buyer@example.com") == ""
    # Seed 绑定被冻结，账号可以回到池子里给别的用户
    assert store.get_user(SSEED)["status"] == "frozen"
    # 审计链：请求 → 结论，且都不含邮箱原文
    assert [(e["action"], e["ok"]) for e in audit.recent()] == [
        ("payment.refunded", True), ("payment.refund_requested", True)]
    assert events("payment.refunded")[0]["subject"] == audit.subject_id("buyer@example.com")
    assert "buyer@example.com" not in str(audit.recent())


def test_refund_token_falls_back_to_the_channel_when_nothing_is_recorded_locally(db, audit_db, monkeypatch):
    """本功能上线之前创建的订单没有本地流水号记录 —— 主动问一次渠道。"""
    make_paid_order(provider="stripe", method="stripe")
    channel = use_channel(monkeypatch, Channel(query=payment.ProviderQuery(
        payment.QUERY_PAID, payment.ProviderCallback(
            order_id="ord_1", transaction_id="pi-from-channel", amount="99",
            currency="CNY", provider="stripe", method="stripe"))))
    channel.name = "stripe"

    result = refund.refund_order("ord_1")

    assert result["status"] == "refunded"
    assert channel.queries == ["ord_1"]
    assert channel.refunds[0]["transaction_id"] == "pi-from-channel"


def test_refund_ignores_a_transaction_recorded_for_another_channel(db, audit_db, monkeypatch):
    """订单快照说是 Stripe，本地却记着一个易支付的流水号：不能拿它去退。"""
    make_paid_order(provider="stripe", method="stripe")
    payment.record_settled_transaction("ord_1", payment.ProviderCallback(
        order_id="ord_1", transaction_id="epay-txn", amount="99", currency="CNY",
        provider="epay", method="alipay"))
    channel = Channel(refund_result=payment.ProviderRefund(
        payment.REFUND_FAILED, reason="transaction_unknown"))
    channel.name = "stripe"
    use_channel(monkeypatch, channel)

    result = refund.refund_order("ord_1")

    assert result["status"] == "failed"
    assert channel.refunds[0]["transaction_id"] == ""


# --------------------------------------------------------------------- 失败路径

def test_channel_refusal_restores_the_entitlement(db, audit_db, monkeypatch):
    make_user()
    make_paid_order()
    use_channel(monkeypatch, Channel(refund_result=payment.ProviderRefund(
        payment.REFUND_FAILED, reason="provider_rejected")))

    result = refund.refund_order("ord_1")

    assert result["status"] == "failed" and result["reason"] == "provider_rejected"
    fresh = store.get_order("ord_1", strict=True)
    assert fresh["status"] == "paid" and fresh["expires_at"] == NOW + 30 * 86400
    assert entitlements.effective_tier_for_email("buyer@example.com") == "plus"
    failed = events("payment.refund_failed")
    assert len(failed) == 1 and failed[0]["detail"]["outcome"] == "reverted"
    assert events("payment.refunded") == []


def test_a_failing_channel_request_also_restores_the_entitlement(db, audit_db, monkeypatch):
    make_user()
    make_paid_order()
    use_channel(monkeypatch, Channel(error=RuntimeError("socket down: private-diagnostic")))

    result = refund.refund_order("ord_1")

    assert result["status"] == "failed" and result["reason"] == "provider_unavailable"
    assert store.get_order("ord_1", strict=True)["status"] == "paid"
    assert entitlements.effective_tier_for_email("buyer@example.com") == "plus"


def test_pending_refund_stops_service_but_never_claims_the_money_is_back(db, audit_db, monkeypatch):
    """渠道已受理未确认：既不改回 paid（钱正在退），也不当作已退（钱还没到账）。"""
    make_user()
    make_paid_order()
    use_channel(monkeypatch, Channel(refund_result=payment.ProviderRefund(
        payment.REFUND_PENDING, refund_id="re-1", reason="provider_pending")))

    result = refund.refund_order("ord_1")

    assert result["status"] == "pending"
    assert store.get_order("ord_1", strict=True)["status"] == "refunding"
    # 服务已停：退款确认期间不能再白用
    assert entitlements.effective_tier_for_email("buyer@example.com") == ""
    assert len(events("payment.refund_pending")) == 1
    assert events("payment.refunded") == []


def test_refund_failure_details_are_never_written_to_the_audit_trail(db, audit_db, monkeypatch):
    """审计里只放匿名短码，渠道异常原文（可能含凭据）一律不落。"""
    make_paid_order()
    use_channel(monkeypatch, Channel(error=RuntimeError("secret-channel-detail")))
    refund.refund_order("ord_1")

    assert "secret-channel-detail" not in str(audit.recent())


# --------------------------------------------------------------------- 拒绝情形

@pytest.mark.parametrize("status", ["pending", "failed", "expired"])
def test_only_paid_orders_can_be_refunded(db, audit_db, monkeypatch, status):
    store.create_order("ord_1", "buyer@example.com", "plus-solo-1m", "99", status=status,
                       payment_provider="epay", payment_method="alipay", currency="CNY")
    channel = use_channel(monkeypatch, Channel())

    result = refund.refund_order("ord_1")

    assert result["status"] == "refused" and result["reason"] == "order_not_paid"
    assert channel.refunds == []
    assert store.get_order("ord_1", strict=True)["status"] == status


def test_an_already_refunded_order_is_never_refunded_twice(db, audit_db, monkeypatch):
    make_user()
    make_paid_order()
    channel = use_channel(monkeypatch, Channel())
    assert refund.refund_order("ord_1")["status"] == "refunded"

    second = refund.refund_order("ord_1")

    assert second["status"] == "refused" and second["reason"] == "already_refunded"
    assert len(channel.refunds) == 1  # 只有第一笔真的打到了渠道


def test_a_refund_in_flight_blocks_a_second_request(db, audit_db, monkeypatch):
    make_user()
    make_paid_order()
    use_channel(monkeypatch, Channel(refund_result=payment.ProviderRefund(
        payment.REFUND_PENDING, refund_id="re-1")))
    refund.refund_order("ord_1")

    second = refund.refund_order("ord_1")

    assert second["status"] == "refused" and second["reason"] == "refund_in_progress"


def test_an_unparseable_amount_is_never_guessed(db, audit_db, monkeypatch):
    make_paid_order(amount="not-a-number")
    channel = use_channel(monkeypatch, Channel())

    result = refund.refund_order("ord_1")

    assert result["status"] == "refused" and result["reason"] == "invalid_amount"
    assert channel.refunds == []
    assert store.get_order("ord_1", strict=True)["status"] == "paid"


def test_a_channel_that_is_no_longer_configured_refuses_instead_of_faking_success(db, audit_db, monkeypatch):
    make_paid_order()
    monkeypatch.setattr(payment, "get_provider", lambda name=None: None)

    result = refund.refund_order("ord_1")

    assert result["status"] == "refused" and result["reason"] == "provider_unconfigured"
    assert store.get_order("ord_1", strict=True)["status"] == "paid"


def test_an_order_without_a_channel_snapshot_is_refused(db, audit_db, monkeypatch):
    store.create_order("ord_1", "buyer@example.com", "plus-solo-1m", "99", status="paid")
    use_channel(monkeypatch, Channel())

    result = refund.refund_order("ord_1")

    assert result["status"] == "refused" and result["reason"] == "provider_unconfigured"


def test_an_unknown_order_is_refused_without_touching_any_channel(db, audit_db, monkeypatch):
    channel = use_channel(monkeypatch, Channel())
    result = refund.refund_order("ord_missing")
    assert result["status"] == "refused" and result["reason"] == "unknown_order"
    assert channel.refunds == []


# ------------------------------------------------------------------------ 并发

def test_concurrent_refund_clicks_reach_the_channel_exactly_once(db, audit_db, monkeypatch):
    """认领是原子的：手抖点两次、或两个人同时点，也只能退一笔钱。"""
    make_user()
    make_paid_order()
    channel = use_channel(monkeypatch, Channel())
    barrier = threading.Barrier(2)
    results = {}

    def attempt(key):
        barrier.wait(timeout=10)
        try:
            results[key] = refund.refund_order("ord_1")["status"]
        except Exception as exc:  # pragma: no cover
            results[key] = f"error:{type(exc).__name__}"

    threads = [threading.Thread(target=attempt, args=(name,)) for name in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert len(channel.refunds) == 1
    assert sorted(results.values()) == ["refunded", "refused"]
    assert store.get_order("ord_1", strict=True)["status"] == "refunded"


# ------------------------------------------------------------------ 权益与试用

def test_a_refunded_order_can_no_longer_be_reactivated_by_a_late_callback(db, audit_db, monkeypatch):
    """退款之后渠道又投递了一次「已支付」：不能再把这张单变回 paid。

    否则「退款」只值一次回调的延迟 —— 用户拿到了钱，随后回调把套餐重新点亮。
    """
    make_user()
    make_paid_order()
    use_channel(monkeypatch, Channel())
    assert refund.refund_order("ord_1")["status"] == "refunded"

    class LateChannel:
        name = "epay"
        is_mock = False

    callback = payment.ProviderCallback(order_id="ord_1", transaction_id="txn-late",
                                        amount="99", currency="CNY", provider="epay",
                                        method="alipay")
    with pytest.raises(payment.PaymentError) as exc:
        payment.validate_callback(LateChannel(), callback)
    assert exc.value.reason == "order_not_payable"
    assert store.get_order("ord_1", strict=True)["status"] == "refunded"
    assert entitlements.effective_tier_for_email("buyer@example.com") == ""


def test_a_pending_refund_is_also_closed_to_late_callbacks(db, audit_db, monkeypatch):
    make_user()
    make_paid_order()
    use_channel(monkeypatch, Channel(refund_result=payment.ProviderRefund(
        payment.REFUND_PENDING, refund_id="re-1")))
    refund.refund_order("ord_1")

    class LateChannel:
        name = "epay"
        is_mock = False

    with pytest.raises(payment.PaymentError) as exc:
        payment.validate_callback(LateChannel(), payment.ProviderCallback(
            order_id="ord_1", transaction_id="txn-1", amount="99", currency="CNY",
            provider="epay", method="alipay"))
    assert exc.value.reason == "order_not_payable"


def test_a_refunded_user_falls_back_to_an_unused_registration_trial(db, audit_db, monkeypatch):
    """退款与「注册试用」的交互：这是**刻意保持不变**的既有语义。

    试用是注册时发的入场券，与付款是两回事；退款把付费权益撤掉之后，用户手里那份
    从未被消耗的试用仍然可用（``trials._has_ever_purchased`` 只看 ``paid`` 订单，
    而试用本身由 ``seed_lifecycle._entitlement`` 独立判定）。因此 Seed 绑定不会被
    冻结 —— ``revoked=False`` 是正确的结论，不是失败。

    如果运营上希望退款也永久关闭试用，要改的是 ``utils/trials`` 与 seed 生命周期的
    判据；这条用例把这个边界钉住，免得日后被误当成 bug 修成「退款后订单还是 paid」。
    """
    store.create_user_with_trial("trial@example.com", password_hash="synthetic",
                                 seed="seed-trial-1", status="active",
                                 trial_tier="plus", trial_total=3)
    make_paid_order(email="trial@example.com")
    use_channel(monkeypatch, Channel())

    assert entitlements.effective_tier_for_email("trial@example.com") == "plus"
    result = refund.refund_order("ord_1")

    assert result["status"] == "refunded"
    assert store.get_order("ord_1", strict=True)["status"] == "refunded"
    # 试用仍在 → 用户没有被退款动作牵连到「连试用都没了」
    assert entitlements.effective_tier_for_email("trial@example.com") == "plus"
    assert store.get_user("seed-trial-1")["status"] in ("active", "trial")
    # 绑定没被冻结这件事必须如实反映在结论里，不能伪装成「已回收」
    assert result["revoked"] is False
