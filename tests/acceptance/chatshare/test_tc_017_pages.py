"""TC-017: approved user and operator surfaces expose real product state."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

import app  # noqa: F401 -- register the production routes before importing handlers
from app import templates
from gateway import admin, admin_ops, admin_pool, communications, notifications, saas, subscriptions
from gateway import usage_details as usage_details_page
from test_memory_fixture_support import prepared_memory_off, benefits_account
from utils import configs, seed_lifecycle, store, trials


TEMPLATES_DIR = Path(__file__).resolve().parents[3] / "templates"
EMAIL = "surface-owner@example.test"

USER_ENTRYPOINTS = {
    "/dashboard": "你的套餐",
    "/store": "选购套餐",
    "/subscriptions": "套餐与订单",
    "/usage": "使用记录",
    "/announcements": "公告板",
    "/settings": "账户设置",
}

ADMIN_GROUPS = ("总览", "用户与交易", "资源与运行", "内容与设置")


@pytest.fixture(autouse=True)
def rendered_surface(db, monkeypatch):
    monkeypatch.setattr(templates.env.loader, "searchpath", [str(TEMPLATES_DIR)])
    templates.env.cache.clear()
    monkeypatch.setattr(saas, "_page_auth", lambda request: (EMAIL, None))
    monkeypatch.setattr(subscriptions, "page_auth", lambda request: (EMAIL, None))
    monkeypatch.setattr(communications, "page_auth", lambda request: (EMAIL, None))
    # /usage is now owned by gateway.usage_details; patch its auth seam as well
    # as the legacy saas aliases so the contract fixture remains authenticated.
    monkeypatch.setattr(usage_details_page, "page_auth", lambda request: (EMAIL, None))
    monkeypatch.setattr(admin, "require_ip_whitelist", lambda request: None)
    monkeypatch.setattr(admin, "check_rate_limit", lambda *args, **kwargs: None)
    monkeypatch.setattr(admin, "get_admin_secrets", lambda: ["synthetic-admin-password"])
    monkeypatch.setattr(admin, "is_admin_authorized", lambda request: True)
    yield


@pytest.fixture
def client():
    surface = FastAPI()
    for path, handler in {
        "/dashboard": saas.dashboard_page,
        "/store": saas.store_page,
        "/subscriptions": subscriptions.subscriptions_page,
        "/usage": saas.usage_page,
        "/announcements": communications.announcements_page,
        "/settings": saas.settings_page,
        "/help": saas.help_page,
        "/admin": admin.routing_admin_overview_page,
        "/admin/orders": admin.routing_admin_orders_page,
        "/admin/pool": admin_pool.routing_admin_pool_page,
        "/admin/capacity": admin_ops.capacity_page,
    }.items():
        surface.add_api_route(path, handler, methods=["GET"], response_class=HTMLResponse)
    with TestClient(surface) as browser:
        yield browser


def test_tc_017_user_six_entrypoints_share_product_navigation_without_wallet_copy(client, db):
    _trial_user(db)
    for path, heading in USER_ENTRYPOINTS.items():
        response = client.get(path, headers={"accept": "text/html"})
        assert response.status_code == 200, path
        assert heading in response.text, path
        for href in ("/dashboard", "/store", "/wallet", "/usage", "/announcements", "/benefits", "/help", "/settings"):
            assert f'href="{href}"' in response.text, f"{path} is missing navigation entry {href}"
        assert "钱包" not in response.text
        assert "储值" not in response.text


def test_tc_017_operator_navigation_has_four_groups_without_consumer_purchase_link(client):
    for path in ("/admin", "/admin/orders", "/admin/pool", "/admin/capacity"):
        response = client.get(path, headers={"accept": "text/html"})
        assert response.status_code == 200, path
        for group in ADMIN_GROUPS:
            assert group in response.text, f"{path} is missing group {group}"
        assert "选购套餐" not in response.text


def _trial_user(db, *, total: int = 3, email: str = EMAIL, seed: str = "surface-seed") -> str:
    db.create_user_with_trial(
        email, password_hash="synthetic-password-hash", seed=seed, status="active",
        trial_tier="plus", trial_total=total,
    )
    return seed


def test_tc_017_dashboard_allows_a_new_trial_when_formal_shared_capacity_is_zero(client, db, monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 0, raising=False)
    seed = _trial_user(db)
    store.upsert_account("surface-plus", plan_type="plus", status="healthy")
    prepared_memory_off("surface-plus")

    page = client.get("/dashboard", headers={"accept": "text/html"})

    assert page.status_code == 200
    assert "开始试用" in page.text
    assert f'/?token={seed}' in page.text
    assert "试用容量暂未开放" not in page.text


def test_tc_017_dashboard_counts_only_successes_and_distinguishes_inflight_third_trial(
        client, db, monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 1, raising=False)
    seed = _trial_user(db)
    assert (first := trials.reserve(seed))
    assert trials.settle(first, seed)
    assert (failed := trials.reserve(seed))
    assert trials.release(failed, seed)
    after_failure = client.get("/dashboard", headers={"accept": "text/html"})
    assert "剩余 2 次" in after_failure.text
    assert "成功回复后计次" in after_failure.text

    assert (second := trials.reserve(seed))
    assert trials.settle(second, seed)
    assert (third := trials.reserve(seed))
    assert third
    inflight = client.get("/dashboard", headers={"accept": "text/html"})
    assert "已用 2 次 · 进行中 1 次" in inflight.text
    assert "当前有请求正在生成" in inflight.text
    assert "3 次试用已用完" not in inflight.text


def test_tc_017_subscription_actions_and_help_follow_no_refund_policy_without_credentials(
        client, db, monkeypatch):
    _trial_user(db)
    store.create_order("surface-paid-order", EMAIL, "plus-shared-1m", "100", status="pending")
    assert store.activate_order("surface-paid-order", 1_900_000_000)
    store.upsert_account(
        "sess-synthetic-upstream-credential", plan_type="plus", status="healthy",
        refresh_info='{"token":"access-synthetic-upstream-credential"}',
    )

    subscriptions_page = client.get("/subscriptions", headers={"accept": "text/html"})
    help_page = client.get("/help", headers={"accept": "text/html"})

    assert subscriptions_page.status_code == help_page.status_code == 200
    assert "续费" in subscriptions_page.text
    assert "申请退款" not in subscriptions_page.text
    assert "普通购买不退款" in help_page.text
    assert "客服尚未配置" not in help_page.text
    assert "客服就在群里" in help_page.text
    assert "sess-synthetic-upstream-credential" not in subscriptions_page.text + help_page.text
    assert "access-synthetic-upstream-credential" not in subscriptions_page.text + help_page.text


def test_tc_017_admin_capacity_separates_formal_occupancy_from_trial_visibility(client, db, monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 1, raising=False)
    store.upsert_account("surface-plus", plan_type="plus", status="healthy")
    prepared_memory_off("surface-plus")
    _trial_user(db, total=0, email="paid@example.test", seed="paid-seed")
    store.upsert_user("paid-seed", current_account="surface-plus", plan_type="plus", status="active")
    store.create_order("surface-formal-order", "paid@example.test", "plus-shared-1m", "100", status="pending")
    assert store.activate_order("surface-formal-order", 1_900_000_000)
    store.upsert_account("surface-benefits", plan_type="plus", status="healthy")
    prepared_memory_off("surface-benefits")
    benefits_account("surface-benefits")
    trial_seed = _trial_user(db, email="trial@example.test", seed="trial-seed")
    assert seed_lifecycle.route_seed(trial_seed, 1) == "surface-benefits"

    assert store.reserve_trial("surface-running-trial", "trial@example.test", trial_seed, 1)
    page = client.get("/admin/capacity", headers={"accept": "text/html"})

    assert page.status_code == 200
    assert 'aria-label="1 个占位"' in page.text
    assert "1 / 1" in page.text
    assert "试用执行 1" in page.text
