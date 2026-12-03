"""TC-017 Dashboard data projections and failure states."""
from __future__ import annotations

import time
from html.parser import HTMLParser
from pathlib import Path
import re

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

import app  # noqa: F401 -- initialise production handlers before mounting a test surface
from app import templates
from gateway import saas
from utils import store


EMAIL = "dashboard-data@example.test"
SEED = "dashboard-data-seed"
TEMPLATES_DIR = Path(__file__).resolve().parents[3] / "templates"


@pytest.fixture(autouse=True)
def dashboard_surface(db, monkeypatch):
    monkeypatch.setattr(templates.env.loader, "searchpath", [str(TEMPLATES_DIR)])
    templates.env.cache.clear()
    monkeypatch.setattr(saas, "_page_auth", lambda request: (EMAIL, None))


@pytest.fixture
def client():
    surface = FastAPI()
    surface.add_api_route("/dashboard", saas.dashboard_page, methods=["GET"], response_class=HTMLResponse)
    with TestClient(surface, raise_server_exceptions=False) as browser:
        yield browser


def _user(db):
    db.create_user_with_trial(
        EMAIL, password_hash="synthetic-password-hash", seed=SEED, status="active",
        trial_tier="plus", trial_total=3,
    )
    db.upsert_account("surface-pro", plan_type="pro", status="healthy")


def _paid(db, order_id: str, plan: str, expires_at: int):
    db.create_order(order_id, EMAIL, plan, "100", status="pending")
    assert db.activate_order(order_id, expires_at)


class _PlanCardParser(HTMLParser):
    _VOID_ELEMENTS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cards = []
        self._active = None
        self._depth = 0
        self._active_link = None

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if self._active is None and fields.get("data-plan-id"):
            self._active = {"plan_id": fields["data-plan-id"], "links": [], "text": []}
            self._depth = 1
        elif self._active is not None and tag not in self._VOID_ELEMENTS:
            self._depth += 1
        if self._active is not None and tag == "a":
            self._active_link = [fields.get("href") or "", []]
            self._active["links"].append(self._active_link)

    def handle_data(self, data):
        if self._active is None:
            return
        self._active["text"].append(data)
        if self._active_link is not None:
            self._active_link[1].append(data)

    def handle_endtag(self, tag):
        if self._active is None:
            return
        if tag == "a":
            self._active_link = None
        if tag not in self._VOID_ELEMENTS:
            self._depth -= 1
        if self._depth == 0:
            self.cards.append(self._active)
            self._active = None


def _card(page: str, plan_id: str) -> dict:
    parser = _PlanCardParser()
    parser.feed(page)
    cards = [card for card in parser.cards if card["plan_id"] == plan_id]
    assert len(cards) == 1, f"expected one {plan_id} card, found {len(cards)}"
    return cards[0]


def _has_enter_link(card: dict, tier: str) -> bool:
    accepted_labels = {"进入 ChatGPT", f"进入 {tier}"}
    return any(
        any(label in "".join(parts) for label in accepted_labels) and href not in ("", "#")
        for href, parts in card["links"]
    )


def test_tc_017_dashboard_keeps_each_effective_tier_and_merges_same_tier_renewals(client, db):
    _user(db)
    db.upsert_user(SEED, current_account="surface-pro", plan_type="pro", status="active")
    expires = int(time.time()) + 20 * 86400
    _paid(db, "plus-renewal-a", "plus-shared-1m", expires)
    _paid(db, "plus-renewal-b", "plus-shared-1m", expires + 30 * 86400)
    _paid(db, "pro-current", "pro-shared-1m", expires)

    page = client.get("/dashboard")

    assert page.status_code == 200
    assert page.text.count('data-plan-id="plus-shared-1m"') == 1
    assert page.text.count('data-plan-id="pro-shared-1m"') == 1
    identities = re.findall(r'data-entitlement-id="([^"]+)"', page.text)
    assert len(identities) == 2
    assert len(set(identities)) == 2


def test_tc_017_dashboard_keeps_old_paid_binding_without_cloning_it_to_a_lower_tier(client, db):
    _user(db)
    db.upsert_user(SEED, current_account="surface-pro", plan_type="pro", status="active")
    expires = int(time.time()) + 20 * 86400
    _paid(db, "plus-still-paid", "plus-shared-1m", expires)
    _paid(db, "pro-bound", "pro-shared-1m", expires)

    page = client.get("/dashboard")

    assert page.status_code == 200
    pro = _card(page.text, "pro-shared-1m")
    plus = _card(page.text, "plus-shared-1m")
    assert _has_enter_link(pro, "Pro")
    assert not _has_enter_link(plus, "Plus")
    assert "已付款待开通" in "".join(plus["text"])


def test_tc_017_dashboard_keeps_another_tier_available_after_one_tier_expires(client, db):
    _user(db)
    db.upsert_user(SEED, current_account="surface-pro", plan_type="pro", status="active")
    now = int(time.time())
    _paid(db, "plus-expired", "plus-shared-1m", now - 60)
    _paid(db, "pro-current", "pro-shared-1m", now + 20 * 86400)

    page = client.get("/dashboard")

    assert page.status_code == 200
    assert "套餐已过期" in "".join(_card(page.text, "plus-shared-1m")["text"])
    assert _has_enter_link(_card(page.text, "pro-shared-1m"), "Pro")


def test_tc_017_dashboard_returns_503_instead_of_empty_state_when_subscription_read_fails(client, monkeypatch):
    def unavailable(*args, **kwargs):
        raise store.StoreError("synthetic read failure")

    monkeypatch.setattr(saas, "_user_subscriptions", unavailable)

    page = client.get("/dashboard")

    assert page.status_code == 503
    assert "套餐信息暂时读取失败" in page.text
