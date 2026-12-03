"""Public pages bypass stale edge CSS without flushing unrelated assets."""
import hashlib
import re
from pathlib import Path

from httpx import AsyncClient, ASGITransport
from carpool.public_web import build


async def test_public_pages_reference_current_css_content_version(db):
    css = Path(__file__).parents[1] / 'carpool' / 'static' / 'public.css'
    expected = '/static/public.css?v=' + hashlib.sha256(css.read_bytes()).hexdigest()[:10]
    app = build(db, origin='https://public.test', mirror_origin='https://mirror.test',
                entry_key='synthetic-key', queue_enabled=True)
    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as client:
        for page in ('/', '/queue'):
            response = await client.get(page)
            assert response.status_code == 200
            links = re.findall(r'href="([^"]*public\.css[^"]*)"', response.text)
            assert links == [expected]
        response = await client.get(expected)
        assert response.status_code == 200
        assert response.content == css.read_bytes()
        assert b'.queue-panel' in response.content
