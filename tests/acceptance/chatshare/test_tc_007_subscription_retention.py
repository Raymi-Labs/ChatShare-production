"""TC007: subscription history uses each delivered tier's actual retained Seat.

Real payment settlement, entitlement activation/reconciliation, device auth and
HTTP/Jinja rendering. Clock travel is local; no viewmodel or Seat is fabricated.
"""
import html
from pathlib import Path
import re
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jinja2 import FileSystemLoader

import app
from gateway import subscriptions, user
from utils import configs, entitlement_store as ledger, seat_store, store
from test_memory_fixture_support import prepared_memory_off

NOW = 1_800_000_000
DAY = 86400
EMAIL = 'subscription-owner@example.test'
SID = 'subscription-owner-device'


@pytest.fixture
def surface(db, monkeypatch):
    clock = [NOW]
    monkeypatch.setattr(time, 'time', lambda: clock[0])
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    monkeypatch.setattr(configs, 'chat_hosts', {'plus': 'plus.chatshare.test', 'pro': 'pro.chatshare.test'})
    monkeypatch.setattr(app.templates.env, 'loader', FileSystemLoader(str(Path(__file__).resolve().parents[3]/'templates')))
    app.templates.env.cache.clear()
    for email in (EMAIL, 'foreign-subscriptions@example.test'):
        store.create_user_with_trial(email, password_hash='synthetic', seed=email+'-seed',
                                     status='active', trial_tier='plus', trial_total=0)
    assert store.create_user_session(SID, EMAIL, now=NOW, expires_at=NOW+90*DAY)
    for tier in ('plus', 'pro'):
        store.upsert_account('synthetic-subscription-'+tier, plan_type=tier, status='healthy')
    api = FastAPI()
    api.add_api_route('/subscriptions', subscriptions.subscriptions_page, methods=['GET'])
    return SimpleNamespace(clock=clock, client=TestClient(api, raise_server_exceptions=False))


def buy(surface, tier, *, start=NOW, days=7, oid=None, deliver=True, email=EMAIL):
    surface.clock[0] = start
    token = 'synthetic-subscription-'+tier
    prepared_memory_off(token, now=start)
    suffix = {1: '1d', 7: '1w', 30: '1m'}[days]
    oid = oid or 'subscription-'+tier
    store.create_order(oid, email, tier+'-shared-'+suffix, '100')
    assert store.settle_order(oid, now=start)
    ent = next(e for e in ledger.sync_user_entitlements(email, now=start)['entitlements'] if e['tier']==tier)
    if deliver:
        ent = ledger.activate_entitlement(email, ent['entitlement_id'], now=start)
        assert ent['status'] == 'active'
    return ent


def seat(ent):
    with store._connect() as conn:
        return seat_store.get(conn, ent['entitlement_id'])


def advance(surface, now):
    surface.clock[0] = now
    for tier in ('plus', 'pro'):
        prepared_memory_off('synthetic-subscription-'+tier, now=now)
    ledger.sync_user_entitlements(EMAIL, now=now)


def sections(surface):
    signed = user._issue_session(EMAIL, sid=SID)
    response = surface.client.get('/subscriptions?email=foreign-subscriptions@example.test',
        headers={'cookie': configs.user_session_cookie+'='+signed})
    assert response.status_code == 200, response.text
    raw = re.findall(r'<section\b[^>]*class="sub"[^>]*>(.*?)</section>', response.text, re.S)
    assert raw, 'Subscription HTTP response must contain real rendered windows'
    text = [html.unescape(re.sub('<[^>]+>', ' ', value)) for value in raw]
    return {tier: [value for value in text if re.search(r'\b'+tier+r'\b', value, re.I)]
            for tier in ('plus', 'pro')}


def assert_holding(section, until, days):
    assert '已到期 · 保留中' in section
    assert '数据保留至 '+time.strftime('%Y-%m-%d', time.localtime(until)) in section
    assert '保留期 '+str(days)+' 天' in section


def test_expired_plus_shows_its_retention_while_pro_remains_active(surface):
    plus = buy(surface, 'plus')
    pro = buy(surface, 'pro', days=30)
    advance(surface, NOW+7*DAY+10)
    assert not seat(plus).released and not seat(pro).released
    page = sections(surface)
    assert_holding(page['plus'][0], NOW+8*DAY, 1)
    assert '生效中' in page['pro'][0] and '数据保留至' not in page['pro'][0]


def test_two_expired_tiers_display_separate_seat_retention_deadlines(surface):
    plus = buy(surface, 'plus')
    pro = buy(surface, 'pro', start=NOW-23*DAY, days=30)
    advance(surface, NOW+7*DAY+10)
    assert not seat(plus).released and not seat(pro).released
    page = sections(surface)
    assert_holding(page['plus'][0], NOW+8*DAY, 1)
    assert_holding(page['pro'][0], NOW+10*DAY, 3)


def test_releasing_plus_does_not_erase_pro_retention(surface):
    plus = buy(surface, 'plus')
    pro = buy(surface, 'pro', start=NOW-23*DAY, days=30)
    pro_before = seat(pro)
    advance(surface, NOW+8*DAY+10)
    assert seat(plus).released and seat(pro) == pro_before
    page = sections(surface)
    assert '已结束' in page['plus'][0] and '数据保留至' not in page['plus'][0]
    assert_holding(page['pro'][0], NOW+10*DAY, 3)


def test_renewing_held_plus_restores_original_seat_without_changing_pro(surface):
    plus = buy(surface, 'plus')
    pro = buy(surface, 'pro', days=30)
    plus_before, pro_before = seat(plus), seat(pro)
    advance(surface, NOW+7*DAY+10)
    renewed = buy(surface, 'plus', start=surface.clock[0], days=1, oid='renewed-plus')
    assert renewed['entitlement_id'] == plus['entitlement_id']
    assert (seat(plus).account_id, seat(plus).generation) == (plus_before.account_id, plus_before.generation)
    assert seat(pro) == pro_before
    assert store.get_order('subscription-pro')['expires_at'] == NOW+30*DAY
    page = sections(surface)
    assert len(page['plus']) == 2
    assert sum('生效中' in value for value in page['plus']) == 1
    assert sum('已结束' in value for value in page['plus']) == 1
    assert all('数据保留至' not in value for value in page['plus'])
    assert '生效中' in page['pro'][0]


def test_paid_history_without_delivered_seat_never_claims_retained_capacity(surface):
    plus = buy(surface, 'plus', deliver=False)
    buy(surface, 'pro', days=30, email='foreign-subscriptions@example.test', oid='foreign-order')
    advance(surface, NOW+7*DAY+10)
    assert seat(plus) is None
    page = sections(surface)
    assert not page['pro'], 'Another owner query parameter must not expose their subscription'
    assert '已结束' in page['plus'][0]
    assert '数据保留至' not in page['plus'][0] and '席位仍为你占用' not in page['plus'][0]
