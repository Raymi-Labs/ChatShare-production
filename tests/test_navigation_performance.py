"""Catalog capacity is fresh, but computed once per vehicle, not duration."""
from test_catalog_pages import browser
from utils import plans, seed_lifecycle, launch_pricing, catalog_store, store


def test_catalog_capacity_is_shared_by_duration_but_never_between_requests(browser, monkeypatch):
    client, _ = browser
    catalog_store.all_rows()
    with store._connect() as conn:
        launch_pricing.apply(conn, expected_fingerprint=launch_pricing.fingerprint(conn))
    original = seed_lifecycle.capacity_check
    calls = []
    def measured(tier, density, **kwargs):
        calls.append((tier, density, kwargs.get('seat_count')))
        return original(tier, density, **kwargs)
    monkeypatch.setattr(seed_lifecycle, 'capacity_check', measured)
    first = client.get('/store')
    assert first.status_code == 200
    vehicles = {(p['tier'], p['density'], p['seat_count']) for p in plans.all_plans()}
    assert set(calls) == vehicles
    assert len(calls) == len(vehicles)
    before = first.context['availability']
    store.upsert_account('ready', plan_type='plus', status='unhealthy')
    calls.clear()
    second = client.get('/store')
    assert len(calls) == len(vehicles)
    assert second.context['availability'] != before
    assert second.headers['cache-control'] == 'no-store'


def test_public_theme_is_content_versioned_but_private_html_is_not_cached(browser):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from gateway.website_assets import THEME_URL, website_theme
    client, _ = browser
    response = client.get('/store')
    assert response.headers['cache-control'] == 'no-store'
    assert f'href="{THEME_URL}"' in response.text
    api = FastAPI()
    api.add_api_route('/website-assets/theme-{version}.css', website_theme)
    with TestClient(api) as assets:
        css = assets.get(THEME_URL)
        assert css.status_code == 200
        assert css.headers['cache-control'] == 'public, max-age=31536000, immutable'
        assert css.headers['content-type'].startswith('text/css')
        assert assets.get('/website-assets/theme-wrong.css').status_code == 404
