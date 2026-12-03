"""Brand UI routes must not add upstream probes or weaken business auth."""
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'tests/commercial_acceptance'))
from test_site_http import env
from fastapi.testclient import TestClient
import re

def test_home_navigation_faq_and_sources(env):
    make,*_=env
    with TestClient(make()) as client:
        response=client.get('/')
        assert response.status_code==200 and not response.history
        html=response.text
        assert html.split('class="faq-summary"',1)[1].split('</section>',1)[0].count('<details>')==8
        assert 'class="showcase-slide"' not in html
        assert 'id="home-video"' in html and 'preload="none"' in html
        assert 'autoplay' not in html and '<figcaption>' not in html
        assert html.split('class="sharing-options"',1)[1].split('</section>',1)[0].count('<article>')==2
        assert 'class="public-entry button small" href="https://public.chatshare.tv/"' in html
        assert 'class="sidebar"' not in html
        assert re.findall(r'href="([^"]+)"',html.split('id="primary-nav"',1)[1].split('</nav>',1)[0])==['/','/app','/plans','/orders','/announcements','/help']
        assert '官方素材展示使用场景，界面版本与本站开放功能可能不同。' not in response.text
        for image in re.findall(r'<img[^>]+src="([^"]+)"',html):
            r=client.get(image);assert r.status_code==200 and r.headers['content-type'].startswith('image/')

def test_home_video_is_local_and_supports_seeking(env):
    make,*_=env
    with TestClient(make()) as client:
        poster=client.get('/static/media/chatgpt-tribute-poster.webp')
        assert poster.status_code==200 and poster.headers['content-type']=='image/webp'
        media=client.get('/static/media/chatgpt-tribute.mp4',headers={'Range':'bytes=0-1023'})
        assert media.status_code==206 and len(media.content)==1024
        assert media.headers['content-type']=='video/mp4'
        assert media.headers['content-range'].startswith('bytes 0-1023/')

def test_announcement_and_deep_link_protection(env):
    make,*_=env
    with TestClient(make()) as client:
        for path in ['/','/plans','/announcements','/help','/login','/register','/recover']:
            r=client.get(path);assert r.status_code==200
            html=r.text
            assert 'id="announcement-modal"' in html
            assert '1126584370' in r.text
        html=client.get('/announcements').text
        assert 'id="community"' in html and 'class="announcement-timeline"' in html
        for path in ['/app','/orders','/profile']:
            r=client.get(path,follow_redirects=False)
            assert r.status_code==303 and r.headers['location'].startswith('/login?next=')

def test_home_uses_local_catalog_not_capacity_or_health(env):
    make,_,_,mirror,_=env
    async def forbidden(*args):raise AssertionError('Home must not probe mirror')
    mirror.capacity=forbidden;mirror.health=forbidden
    with TestClient(make()) as client:
        assert client.get('/').status_code==200
