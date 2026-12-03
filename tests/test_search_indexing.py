from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import HTMLResponse

from utils.search_indexing import SearchIndexingBoundary


def client():
    app = FastAPI()

    @app.get('/')
    async def home():
        return HTMLResponse('<html><head><title>home</title></head><body><h1>home</h1></body></html>')

    @app.get('/private')
    async def private():
        return HTMLResponse('<html><body>private</body></html>')

    app.add_middleware(SearchIndexingBoundary)
    return TestClient(app)


def test_public_host_serves_crawler_files_and_public_sitemap():
    c = client()
    robots = c.get('/robots.txt', headers={'host': 'chatshare.tv'})
    assert robots.status_code == 200
    assert 'Allow: /' in robots.text
    assert 'https://chatshare.tv/sitemap.xml' in robots.text

    sitemap = c.get('/sitemap.xml', headers={'host': 'chatshare.tv'})
    assert sitemap.status_code == 200
    assert 'https://chatshare.tv/' in sitemap.text
    assert 'https://chatshare.tv/help' in sitemap.text


def test_unknown_host_is_not_given_public_sitemap():
    c = client()
    assert c.get('/sitemap.xml', headers={'host': 'example.test'}).status_code == 404
    assert 'Disallow: /' in c.get('/robots.txt', headers={'host': 'example.test'}).text


def test_non_public_html_is_marked_noindex():
    response = client().get('/private', headers={'host': 'chatshare.tv'})
    assert response.status_code == 200
    assert response.headers['x-robots-tag'] == 'noindex, nofollow'


def test_public_html_keeps_indexable_response_headers():
    response = client().get('/', headers={'host': 'chatshare.tv'})
    assert response.status_code == 200
    assert 'noindex' not in response.headers.get('x-robots-tag', '')


def test_baidu_ownership_file_is_exact_and_limited_to_website():
    c = client()
    path = '/baidu_verify_codeva-dOi9ah38Cb.html'
    headers = {'host': 'chatshare.tv'}
    response = c.get(path, headers=headers)
    assert response.status_code == 200
    assert response.content == b'd754821f306385c47758c0bb232cadaf'
    assert response.headers['x-robots-tag'] == 'noindex'
    head = c.head(path, headers=headers)
    assert head.status_code == 200 and head.content == b''
    assert head.headers['content-length'] == '32'
    for host in ('plus.chatshare.tv', 'pro.chatshare.tv', 'free.chatshare.tv', 'example.test'):
        assert c.get(path, headers={'host': host}).status_code == 404
    for method in ('POST', 'PUT', 'DELETE'):
        assert c.request(method, path, headers=headers).status_code == 405
    assert c.get(path + '.other', headers=headers).status_code == 404
    assert path not in c.get('/sitemap.xml', headers=headers).text
