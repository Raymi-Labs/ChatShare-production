"""Public pages bypass stale edge CSS without flushing unrelated assets."""
import hashlib
import re
from pathlib import Path

from carpool.public_web import build
from httpx import ASGITransport, AsyncClient


async def test_public_pages_reference_current_css_content_version(db):
    static = Path(__file__).parents[1] / 'carpool' / 'static'
    app = build(db, origin='https://public.test', mirror_origin='https://mirror.test',
                entry_key='synthetic-key', queue_enabled=True)
    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as client:
        for page, name, hook in (('/', 'public-directory.css', b'.account-row'), ('/queue', 'public.css', b'.queue-panel')):
            css = static / name
            expected = f'/static/{name}?v=' + hashlib.sha256(css.read_bytes()).hexdigest()[:10]
            response = await client.get(page)
            assert response.status_code == 200
            links = re.findall(r'href="([^"]*'+re.escape(name)+r'[^"]*)"', response.text)
            assert links == [expected]
            response = await client.get(expected)
            assert response.status_code == 200
            assert response.content == css.read_bytes()
            assert hook in response.content
