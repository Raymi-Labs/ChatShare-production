"""方案 A「深林」skin on the public-benefit site: assets load, tokens stay shared, behaviour untouched."""
import hashlib
import re
from pathlib import Path

from carpool.public_web import build
from httpx import ASGITransport, AsyncClient

from carpool import admins, clock
from tests.conftest import add_public_account as add_account

STATIC = Path(__file__).parents[1] / 'carpool' / 'static'
TEMPLATES = Path(__file__).parents[1] / 'carpool' / 'templates'


def _v(name):
    return hashlib.sha256((STATIC / name).read_bytes()).hexdigest()[:10]


async def test_visitor_and_admin_pages_load_skin_and_keep_behaviour_hooks(db, at):
    with clock.frozen(at):
        add_account(db, 'plus')
        db.write_now(lambda c: admins.create_on(c, 'operator', 'synthetic-password'))
        app = build(db, origin='https://public.test', mirror_origin='https://mirror.test', entry_key='k', queue_enabled=True)
        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as client:
            for path in ('/queue',):
                html = (await client.get(path)).text
                assert 'class="sl-public"' in html and 'class="sl-brand"' in html, path
                assert f'/static/shenlin-benefit.css?v={_v("shenlin-benefit.css")}' in html, path
                assert 'Chat Share' not in html, path
            home = (await client.get('/')).text
            assert f'/static/public-directory.css?v={_v("public-directory.css")}' in home and '/static/shenlin-benefit.css' not in home
            for hook in ('action="/enter/account/1"', 'id="entry-status"', 'id="accounts"', 'href="/feedback"', 'id="account-search"'):
                assert hook in home, hook
            await client.post('/admin/login', headers={'origin': 'https://public.test'},
                              data={'username': 'operator', 'password': 'synthetic-password'})
            for path in ('/admin', '/admin/slots', '/admin/tasks'):
                html = (await client.get(path)).text
                assert 'class="sl-admin"' in html and 'ChatShare <span>公益后台</span>' in html, path
            for path in ('/static/shenlin-tokens.css', '/static/shenlin-benefit.css', '/static/shenlin-logo.9e6a0651.svg',
                         '/static/fonts/NotoSerifSC-500.2ee8bfd7.woff2', '/static/fonts/NotoSerifSC-700.18deb2b0.woff2'):
                assert (await client.get(path)).status_code == 200, path


def test_feedback_pages_get_skin_through_stylesheet_not_template():
    css = (STATIC / 'public-feedback.css').read_text(encoding='utf-8')
    assert css.startswith("@import url('shenlin-tokens.css');\n@import url('shenlin-benefit.css');\n")
    feedback = (TEMPLATES / 'public_feedback.html').read_text(encoding='utf-8')
    assert 'shenlin' not in feedback  # template stays identical to base for merging with feature/feedback-fixes


def test_token_file_is_shared_verbatim_and_meets_contrast():
    text = (STATIC / 'shenlin-tokens.css').read_text(encoding='utf-8')
    assert _v('shenlin-tokens.css') == '34b845db46'
    t = dict(re.findall(r'--(sl-[a-z0-9-]+):\s*(#[0-9A-Fa-f]{6})', text))

    def lum(h):
        c = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        c = [x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]

    def ratio(a, b):
        hi, lo = sorted((lum(a), lum(b)), reverse=True)
        return (hi + 0.05) / (lo + 0.05)

    for fg in ('sl-ink', 'sl-forest', 'sl-text-2', 'sl-text-3', 'sl-text-4'):
        for bg in ('sl-ivory', 'sl-sand', 'sl-surface'):
            assert ratio(t[fg], t[bg]) >= 4.5, (fg, bg)
    for fg, bg in (('sl-on-forest', 'sl-admin-bg'), ('sl-admin-label', 'sl-admin-bg'), ('sl-ivory', 'sl-admin-active')):
        assert ratio(t[fg], t[bg]) >= 4.5, (fg, bg)


def test_no_external_font_host():
    for path in list(STATIC.glob('*.css')) + list(TEMPLATES.glob('public*.html')):
        text = path.read_text(encoding='utf-8')
        assert 'fonts.googleapis' not in text and 'fonts.gstatic' not in text, path
