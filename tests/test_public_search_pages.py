from pathlib import Path
import xml.etree.ElementTree as ET
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app import templates
from gateway import saas, landing
from utils import configs
from utils.search_indexing import SearchIndexingBoundary

PATHS=('/', '/store', '/help', '/free-trial', '/deep-research', '/guide', '/about', '/privacy', '/terms')

@pytest.fixture
def public(db,monkeypatch):
    monkeypatch.setattr(configs,'app_env','test')
    monkeypatch.setattr(templates.env.loader,'searchpath',[str(Path(__file__).resolve().parents[1]/'templates')])
    templates.env.cache.clear()
    app=FastAPI()
    app.add_api_route('/',landing.landing_page)
    app.add_api_route('/store',saas.store_page)
    app.add_api_route('/help',saas.help_page)
    from gateway.public_pages import public_page
    for path in PATHS[3:]:app.add_api_route(path,public_page)
    app.add_api_route('/checkout',saas.checkout_page)
    app.add_middleware(SearchIndexingBoundary)
    with TestClient(app,base_url='https://chatshare.tv') as c:yield c

def test_anonymous_catalog_visible_checkout_stays_private(public):
    r=public.get('/store');assert r.status_code==200
    assert 'Plus' in r.text and 'Pro' in r.text and '¥' in r.text
    assert '登录后购买' in r.text
    r=public.get('/checkout',follow_redirects=False)
    assert r.status_code in (302,303) and '/signin' in r.headers['location']
    assert 'noindex' in r.headers['x-robots-tag']

@pytest.mark.parametrize('path',PATHS)
def test_public_pages_are_indexable_and_linked(public,path):
    r=public.get(path);assert r.status_code==200
    assert 'noindex' not in r.headers.get('x-robots-tag','')
    assert f'<link rel="canonical" href="https://chatshare.tv{path}">' in r.text
    assert '<meta name="description"' in r.text
    assert 'ChatShare' in r.text
    assert 'href="/store"' in r.text and 'href="/help"' in r.text
    assert 'href="/privacy"' in r.text and 'href="/terms"' in r.text

def test_sitemap_only_public_pages(public):
    r=public.get('/sitemap.xml');assert r.status_code==200
    urls=[node.text for node in ET.fromstring(r.text).iter('{http://www.sitemaps.org/schemas/sitemap/0.9}loc')]
    assert set(urls)=={'https://chatshare.tv'+p for p in PATHS}
    assert '/dashboard' not in r.text and '/checkout' not in r.text

def test_unknown_and_token_routes_not_indexable(public):
    assert 'noindex' in public.get('/?token=synthetic').headers['x-robots-tag']
    assert 'noindex' in public.get('/missing-page').headers['x-robots-tag']
    assert 'Disallow: /' in public.get('/robots.txt',headers={'host':'plus.chatshare.tv'}).text

def test_private_metadata_never_added_on_unknown_host(public):
    r=public.get('/guide',headers={'host':'pro.chatshare.tv'})
    assert 'noindex' in r.headers['x-robots-tag']
    assert '<link rel="canonical"' not in r.text
