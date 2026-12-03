"""Inventory remains observable; an unavailable seat never blocks payment.

Formal allocation still honors capacity, retention and exclusive vehicles.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
import re

import pytest
from test_memory_fixture_support import prepared_memory_off
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from gateway import saas
from utils import configs, plans, seed_lifecycle, store

TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"
NOW = 1_800_000_000
DAY = 86400
EMAIL = "buyer@example.com"
SEED = "seed-buyer"
OTHER = "other@example.com"
OTHER_SEED = "seed-other"


@pytest.fixture(autouse=True)
def _templates_resolve_to_the_repo(monkeypatch):
    from app import templates
    monkeypatch.setattr(templates.env.loader, "searchpath", [str(TEMPLATES_DIR)])
    templates.env.cache.clear()


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW)


def _user(email, seed, status="active"):
    store.create_user_with_trial(
        email, password_hash="synthetic", seed=seed, status=status,
        trial_tier="plus", trial_total=0,
    )


def _account(token, tier="plus", status="healthy"):
    store.upsert_account(token, plan_type=tier, status=status)
    if status == "healthy":
        prepared_memory_off(token, now=NOW)


def _occupy(email, seed, account, plan="plus-solo-1m", *, holding=False):
    store.upsert_user(seed, current_account=account, plan_type=plan.split("-")[0],
                      status="holding" if holding else "active")
    order_id = f"ord-{seed}-{plan}"
    store.create_order(order_id, email, plan, "1", status="pending")
    expires = NOW - DAY if holding else NOW + 30 * DAY
    store.activate_order(order_id, expires)
    if holding:
        created = NOW - 31 * DAY
        with store._WRITE_LOCK, store._connect() as conn:
            conn.execute(
                "UPDATE orders SET created_at=?, expires_at=?, status='paid' WHERE order_id=?",
                (created, expires, order_id),
            )
        store.upsert_user(seed, status="holding")


def _check(tier, density, seed=""):
    return seed_lifecycle.capacity_check(tier, density, now=NOW, seed=seed)


# --------------------------------------------------------------------------- 判据


def test_capacity_check_reuses_candidate_denial_and_sells_an_empty_plus_solo(db, monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 2, raising=False)
    _account("acct-plus")
    result = _check("plus", "solo")
    assert result["ok"] is True
    assert result["reason"] == ""
    assert result["vacant"] >= 1
    assert result["capacity"] >= 1


def test_capacity_check_marks_solo_sold_out_when_the_only_account_is_taken(db, monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 2, raising=False)
    _account("acct-plus")
    _user(OTHER, OTHER_SEED)
    _occupy(OTHER, OTHER_SEED, "acct-plus", "plus-solo-1m")
    result = _check("plus", "solo")
    assert result["ok"] is False
    assert result["reason"] == "sold_out"
    assert result["vacant"] == 0
    assert "暂时售罄" in result["label"]
    assert result["label"].startswith("Plus")


def test_capacity_check_counts_holding_as_used(db, monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 2, raising=False)
    _account("acct-plus")
    _user(OTHER, OTHER_SEED)
    _occupy(OTHER, OTHER_SEED, "acct-plus", "plus-solo-1m", holding=True)
    result = _check("plus", "solo")
    assert result["ok"] is False
    assert result["reason"] == "sold_out"


def test_wallet_subscription_retains_the_holding_deadline(db, monkeypatch):
    _account("acct-plus")
    _user(EMAIL, SEED)
    _occupy(EMAIL, SEED, "acct-plus", "plus-solo-1m", holding=True)
    subscription = saas._user_subscriptions(EMAIL)[0]
    assert subscription["holding"]
    assert "保留至" in subscription["status_text"]


def test_an_unconfigured_shared_capacity_is_not_sold_out(db, monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 0, raising=False)
    _account("acct-plus")
    result = _check("plus", "shared")
    assert result["ok"] is False
    assert result["reason"] == "unconfigured"
    assert "售罄" not in result["label"]
    assert "未配置" in result["label"]


def test_a_bound_trial_does_not_consume_formal_shared_capacity(db, monkeypatch):
    """试用可绑定健康账号，但不减少正式拼车的可售席位。"""
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 1, raising=False)
    _account("acct-plus")
    _user(EMAIL, SEED)
    with store._WRITE_LOCK, store._connect() as conn:
        conn.execute("UPDATE trial_grants SET total=3 WHERE email=?", (EMAIL,))
    store.upsert_user(SEED, current_account="acct-plus", plan_type="plus", status="trial")

    result = _check("plus", "shared")
    snapshot = seed_lifecycle.snapshot_seat_occupancy(now=NOW)

    assert result["ok"] is True
    assert result["used"] == 0 and result["vacant"] == 1
    assert snapshot["seats"]["trial"] == 1


def test_renewal_is_admitted_when_the_buyer_already_holds_the_seat(db, monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 2, raising=False)
    _account("acct-plus")
    _user(EMAIL, SEED)
    _occupy(EMAIL, SEED, "acct-plus", "plus-solo-1m")
    mine = _check("plus", "solo", seed=SEED)
    other = _check("plus", "solo", seed="seed-stranger")
    assert mine["ok"] is True
    assert other["ok"] is False
    assert other["reason"] == "sold_out"


def test_snapshot_sku_cells_share_capacity_check_numbers(db, monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 2, raising=False)
    _account("acct-plus")
    _account("acct-pro", tier="pro")
    snap = seed_lifecycle.snapshot_seat_occupancy(now=NOW)
    for tier in plans.TIERS:
        for density in plans.DENSITIES:
            cell = snap["by_sku"][tier][density]
            checked = seed_lifecycle.capacity_check(tier, density, now=NOW)
            assert cell["used"] == checked["used"]
            assert cell["capacity"] == checked["capacity"]
            assert cell["vacant"] == checked["vacant"]
            assert cell["ok"] == checked["ok"]
            assert cell["reason"] == checked["reason"]
    assert "seats" in snap and "occupied" in snap and "by_tier" in snap


def test_healthy_sibling_remains_sellable_and_counts_as_one_account(db, monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 2)
    store.upsert_account("old", plan_type="plus", status="disabled", real_email="pool@example.test")
    store.upsert_account("new", plan_type="plus", status="healthy", real_email="pool@example.test")
    prepared_memory_off("new", now=NOW)
    assert _check("plus", "shared")["ok"]
    store.upsert_account("old", status="healthy")
    prepared_memory_off("old", now=NOW)
    snap = seed_lifecycle.snapshot_seat_occupancy(now=NOW)
    assert snap["accounts"] == {"healthy": 1, "total": 1}
    assert snap["capacity"] == 2


def test_sku_account_total_includes_unhealthy_identities(db, monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 2)
    _account("healthy-account")
    _account("disabled-account", status="disabled")
    checked = _check("plus", "shared")
    assert checked["accounts"] == 2
    assert checked["healthy"] == 1
    assert checked["capacity"] == 2


def test_global_occupancy_expires_without_waiting_for_the_sweep(db, monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 2)
    _account("acct-plus")
    _user(OTHER, OTHER_SEED)
    _occupy(OTHER, OTHER_SEED, "acct-plus", "plus-solo-1d")
    with store._WRITE_LOCK, store._connect() as conn:
        conn.execute("UPDATE orders SET expires_at=?", (NOW - 1,))
    assert _check("plus", "solo")["ok"]
    assert seed_lifecycle.snapshot_seat_occupancy(now=NOW)["occupied"] == 0


# --------------------------------------------------------------------------- 超市 / 结算


def _store_client(monkeypatch, email=EMAIL):
    monkeypatch.setattr(saas, "page_auth", lambda request: (email, None))
    monkeypatch.setattr(saas, "_current_email", lambda request: email)
    monkeypatch.setattr(saas, "_verify_csrf", lambda request, token: None)
    api = FastAPI()
    from app import app as website_app
    api.router.routes.extend(route for route in website_app.routes
        if getattr(route, "path", "").startswith("/website-assets/")
        and getattr(route, "path", "").endswith(".js"))
    api.add_api_route("/store", saas.store_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/checkout", saas.checkout_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/api/checkout", saas.api_checkout, methods=["POST"])
    api.add_api_route("/api/payment/resume", saas.api_payment_resume, methods=["POST"])
    return api


def test_resume_begins_payment_after_capacity_was_taken(db, monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 2)
    _account("acct-plus")
    _user(EMAIL, SEED)
    store.create_order("pending", EMAIL, "plus-solo-1m", "99", payment_provider="mock")
    _user(OTHER, OTHER_SEED)
    _occupy(OTHER, OTHER_SEED, "acct-plus")
    monkeypatch.setattr(saas.payment, "provider_for_order", lambda order: _BeginPayment())
    with TestClient(_store_client(monkeypatch), follow_redirects=False) as client:
        response = client.post("/api/payment/resume", data={"order_id": "pending"})
    assert response.status_code == 303
    assert response.headers["location"].startswith("/payment/result")
    assert store.get_order("pending")["status"] == "pending"


class _BeginPayment:
    name = "mock"
    is_mock = True

    def begin(self, order):
        return {}


def test_store_shows_capacity_shortage_but_keeps_checkout_enabled(db, monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 2, raising=False)
    _account("acct-plus")
    _user(OTHER, OTHER_SEED)
    _occupy(OTHER, OTHER_SEED, "acct-plus", "plus-solo-1m")
    _user(EMAIL, SEED)
    with TestClient(_store_client(monkeypatch), follow_redirects=False) as client:
        page = client.get("/store", params={"plan": "plus-solo-1m"}).text
        # Interaction text moved from inline code into the versioned public script.
        for source in re.findall(r'<script\b[^>]*src=["\']([^"\']+)["\']', page):
            if source.startswith("/website-assets/"):
                asset = client.get(source)
                assert asset.status_code == 200
                page += asset.text
    assert "暂无正式空位" in page and "等待分配" in page
    assert 'data-sku="plus-solo"' in page
    button = re.search(r'<button\b[^>]*id="store-submit"[^>]*>', page).group(0)
    assert 'disabled' not in button
    payload = re.search(r'<script[^>]*id="website-store-data"[^>]*>(.*?)</script>', page, re.S).group(1)
    availability = json.loads(payload)['availability']
    assert not availability['plus-solo-1m']['ok']
    assert 'plus-shared-1m' in availability


def test_checkout_get_keeps_a_sold_out_sku_payable(db, monkeypatch):
    monkeypatch.setattr(saas.payment, "get_provider", lambda *a, **k: _BeginPayment())
    monkeypatch.setattr(saas.payment, "payment_methods", lambda: [{"value": "alipay", "label": "支付宝"}])
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 2, raising=False)
    _account("acct-plus")
    _user(OTHER, OTHER_SEED)
    _occupy(OTHER, OTHER_SEED, "acct-plus", "plus-solo-1m")
    _user(EMAIL, SEED)
    with TestClient(_store_client(monkeypatch), follow_redirects=False) as client:
        response = client.get("/checkout", params={"plan": "plus-solo-1m"})
    assert response.status_code == 200
    assert 'action="/api/checkout"' in response.text


def test_api_checkout_creates_pending_order_without_reserving_unavailable_supply(db, monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 2, raising=False)
    _account("acct-plus")
    _user(OTHER, OTHER_SEED)
    _occupy(OTHER, OTHER_SEED, "acct-plus", "plus-solo-1m")
    _user(EMAIL, SEED)
    provider = _BeginPayment()
    monkeypatch.setattr(saas.payment, "require_provider", lambda: provider)
    monkeypatch.setattr(saas.payment, "provider_for_method", lambda method: provider)
    monkeypatch.setattr(saas.payment, "get_provider", lambda *a, **k: provider)
    monkeypatch.setattr(saas.payment, "payment_methods", lambda: [{"value": "alipay", "label": "支付宝"}])
    with TestClient(_store_client(monkeypatch), follow_redirects=False) as client:
        response = client.post("/api/checkout", data={
            "plan": "plus-solo-1m", "duration": "1m", "method": "alipay",
            "csrf_token": "test",
            "checkout_intent": saas._checkout_intent("ord_" + "a" * 24, EMAIL, "plus-solo-1m", NOW + 600),
        })
    assert response.status_code == 303
    orders = store.list_orders(email=EMAIL)
    assert len(orders) == 1 and orders[0]["status"] == "pending"
    assert store.get_meta("checkout.capacity.v1:" + orders[0]["order_id"]) is None


def test_capacity_shortage_does_not_record_checkout_as_a_denied_payment(db, monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 2, raising=False)
    _account("acct-plus")
    _user(OTHER, OTHER_SEED)
    _occupy(OTHER, OTHER_SEED, "acct-plus", "plus-solo-1m")
    _user(EMAIL, SEED)
    provider = _BeginPayment()
    monkeypatch.setattr(saas.payment, "require_provider", lambda: provider)
    monkeypatch.setattr(saas.payment, "provider_for_method", lambda method: provider)
    monkeypatch.setattr(saas.payment, "payment_methods", lambda: [{"value": "alipay", "label": "支付宝"}])
    with TestClient(_store_client(monkeypatch), follow_redirects=False) as client:
        client.post("/api/checkout", data={
            "plan": "plus-solo-1m", "duration": "1m", "method": "alipay",
            "csrf_token": "test",
            "checkout_intent": saas._checkout_intent("ord_" + "a" * 24, EMAIL, "plus-solo-1m", NOW + 600),
        })
    rows = seed_lifecycle.list_capacity_denials()
    assert rows == []
    assert len(store.list_orders(email=EMAIL)) == 1


def test_renewal_checkout_is_not_blocked_as_sold_out(db, monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 2, raising=False)
    _account("acct-plus")
    _user(EMAIL, SEED)
    _occupy(EMAIL, SEED, "acct-plus", "plus-solo-1m")
    result = seed_lifecycle.capacity_check("plus", "solo", now=NOW, seed=SEED)
    assert result["ok"] is True


def test_checkout_displays_measured_quota_range_without_holding_inventory(db,monkeypatch):
    from utils import feature_quota_service
    from datetime import datetime,timezone
    _user(EMAIL,SEED)
    _account('quota-plus')
    aid=store.get_account('quota-plus')['account_id']
    feature_quota_service.ingest(aid,{'limits_progress':[{'feature_name':'deep_research','remaining':25,
      'reset_after':datetime.fromtimestamp(NOW+2592000,timezone.utc).isoformat()}]},now=NOW)
    with TestClient(_store_client(monkeypatch),follow_redirects=False) as client:
        response=client.get('/checkout',params={'plan':'plus-solo-1m'})
    assert response.status_code==200
    assert '25–25 次' in response.text and '统计于' in response.text
    assert '续费不重置' in response.text and '付款后按实际分配车位' in response.text
    with store._connect() as c:
        assert c.execute('SELECT COUNT(*) FROM feature_quota_reservations').fetchone()[0]==0
