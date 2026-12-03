"""结算页周期选择与对账摘要的服务端目录契约。"""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from gateway import admin, saas
from utils import plans, store


def test_duration_options_are_ordered_and_server_priced():
    options = plans.duration_options("plus", "solo")
    assert [option["duration"] for option in options] == ["1d", "1w", "1m"]
    assert [option["price"] for option in options] == [6, 32, 99]
    assert [option["days"] for option in options] == [1, 7, 30]
    assert [option["label"] for option in options] == [
        "Plus · 独享 · 1 天", "Plus · 独享 · 1 周", "Plus · 独享 · 1 个月"
    ]


def test_duration_options_reject_unknown_axes():
    assert plans.duration_options("unknown", "solo") == []
    assert plans.duration_options("plus", "unknown") == []


def test_checkout_rejects_disagreement_between_plan_and_duration(db, monkeypatch):
    """浏览器同时提交的可读周期和 plan id 不一致时不能静默按另一周期收费。"""
    monkeypatch.setattr(saas, "_current_email", lambda request: "buyer@example.com")
    monkeypatch.setattr(saas, "_verify_csrf", lambda request, token: None)
    app = FastAPI()
    app.add_api_route("/api/checkout", saas.api_checkout, methods=["POST"])
    with TestClient(app) as client:
        response = client.post("/api/checkout", data={
            "plan": "plus-solo-1m", "duration": "1w", "method": "alipay", "csrf_token": "test"
        })
    assert response.status_code == 400
    assert store.list_orders(email="buyer@example.com") == []


def test_admin_order_view_exposes_cycle_and_unit_price():
    view = admin._order_view({
        "order_id": "ord_cycle", "email": "buyer@example.com", "tier_id": "pro-shared-1w",
        "amount": "20", "currency": "CNY", "payment_provider": "epay",
        "payment_method": "wxpay", "status": "pending", "expires_at": None,
        "created_at": 1700000000, "updated_at": 1700000000,
    }, {})
    assert view["billing_cycle"] == "1w"
    assert view["billing_cycle_label"] == "Pro · 拼车 · 1 周"
    assert view["billing_days"] == 7
    assert view["unit_price"] == 20
