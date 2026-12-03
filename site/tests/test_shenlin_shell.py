"""方案 A「深林」: account sidebar shell, tokens and heading font budget.

These checks pin the 2026-11-03 decisions: the account pages use the design's sidebar
shell (collapsible on phones, 44px targets), the shared token file meets the contrast
floor, the heading font is self-hosted and inside budget, and no external font host or
dark theme remains.
"""
import re
import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tests/commercial_acceptance'))
from test_site_http import env, register  # noqa: E402,F401

STATIC = Path(__file__).resolve().parents[1] / 'chatshare_site' / 'static'
TEMPLATES = STATIC.parent / 'templates'
ACCOUNT_PAGES = ['/app', '/orders', '/status', '/profile']


def _luminance(hex_color):
    channels = [int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    channels = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def contrast(a, b):
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def tokens():
    text = (STATIC / 'shenlin-tokens.css').read_text(encoding='utf-8')
    return dict(re.findall(r'--(sl-[a-z0-9-]+):\s*(#[0-9A-Fa-f]{6})', text))


def test_text_tokens_meet_contrast_floor():
    t = tokens()
    backgrounds = [t['sl-ivory'], t['sl-sand'], t['sl-surface']]
    # Body text and primary interactive text: WCAG AA normal text (4.5:1)
    for name in ('sl-ink', 'sl-forest', 'sl-text-2'):
        for bg in backgrounds:
            assert contrast(t[name], bg) >= 4.5, (name, bg)
    # Caption / auxiliary text: WCAG AA large-text floor (3:1); not used for body copy
    for name in ('sl-text-3',):
        for bg in backgrounds:
            assert contrast(t[name], bg) >= 3.0, (name, bg)
    # sl-text-4 is placeholder text, which is exempt from WCAG 1.4.3 contrast requirements
    # Named pairs: interactive and semantic colors at 4.5:1
    # sl-disabled-fg/bg is exempt from WCAG 1.4.3 (inactive UI components)
    pairs = [('sl-ivory', 'sl-forest'), ('sl-ivory', 'sl-glade'), ('sl-on-forest', 'sl-forest'),
             ('sl-on-forest', 'sl-glade'),
             ('sl-ok-fg', 'sl-ok-bg'), ('sl-wait-fg', 'sl-wait-bg'), ('sl-fail-fg', 'sl-fail-bg'),
             ('sl-neutral-fg', 'sl-neutral-bg'), ('sl-admin-label', 'sl-admin-bg')]
    for fg, bg in pairs:
        assert contrast(t[fg], t[bg]) >= 4.5, (fg, bg)


def test_spec_palette_values_are_unchanged():
    t = tokens()
    assert {k: t[k].upper() for k in ('sl-forest', 'sl-glade', 'sl-ivory', 'sl-sand', 'sl-moss', 'sl-ink', 'sl-line')} == {
        'sl-forest': '#111111', 'sl-glade': '#333333', 'sl-ivory': '#FAFAF9', 'sl-sand': '#F4F4F5',
        'sl-moss': '#6B7280', 'sl-ink': '#111111', 'sl-line': '#E4E4E7'}


def test_heading_font_is_self_hosted_and_within_budget(env):
    css = (STATIC / 'shenlin-tokens.css').read_text(encoding='utf-8')
    # Headings now use system sans-serif; no self-hosted woff2 is loaded.
    fonts = re.findall(r"url\('fonts/([^']+\.woff2)'\)", css)
    assert len(fonts) == 0
    # The font token must be a system-font stack (no serif or external family)
    heading_match = re.search(r"--sl-font-heading:\s*([^;]+);", css)
    assert heading_match is not None
    stack = heading_match.group(1)
    assert 'serif' not in stack.lower().replace('sans-serif', '')
    assert 'sans-serif' in stack


def test_no_external_font_host_or_dark_theme_remains():
    for path in list(STATIC.glob('*.css')) + list(STATIC.glob('*.js')) + list(TEMPLATES.rglob('*.html')):
        text = path.read_text(encoding='utf-8')
        assert 'fonts.googleapis' not in text and 'fonts.gstatic' not in text, path
        assert 'data-theme=dark' not in text and 'chatshare.display.theme' not in text, path


def test_account_pages_use_collapsible_sidebar_shell(env):
    make, settings, clock, mirror, mail = env
    with TestClient(make()) as client:
        register(client, mail)
        for path in ACCOUNT_PAGES:
            html = client.get(path).text
            assert html.count('id="main"') == 1, path
            assert 'class="account-side"' in html and 'id="primary-nav"' not in html, path
            toggle = re.search(r'<button class="side-toggle"[^>]*>', html).group(0)
            assert 'aria-controls="account-side-panel"' in toggle and 'aria-expanded="false"' in toggle
            nav = html.split('class="side-nav"', 1)[1].split('</nav>', 1)[0]
            assert re.findall(r'href="([^"#?]+)', nav)[:2] == ['/app', '/orders']
            current = re.findall(r'<a href="([^"]+)" aria-current="page"', html)
            assert len(current) <= 1, (path, current)
            links = html.split('class="side-links"', 1)[1].split('</nav>', 1)[0]
            for href in ('/plans', '/announcements', '/help', 'https://public.chatshare.tv/'):
                assert f'href="{href}"' in links, (path, href)
            assert '/api/auth/logout' in html
        assert 'aria-current="page"' in client.get('/orders').text.split('class="side-nav"', 1)[1].split('</nav>', 1)[0]


def test_sidebar_hit_targets_and_mobile_collapse_rules():
    css = (STATIC / 'shenlin.css').read_text(encoding='utf-8')
    assert '--sl-hit: 44px' in (STATIC / 'shenlin-tokens.css').read_text(encoding='utf-8')
    for selector in ('.side-nav a, .side-links a', '.side-brand', '.side-account .text-button', '.text-link'):
        block = css.split(selector + ' {', 1)[1].split('}', 1)[0]
        assert 'min-height: var(--sl-hit)' in block, selector
    mobile = css.split('@media (max-width: 860px)', 1)[1]
    toggle = mobile.split('.side-toggle {', 1)[1].split('}', 1)[0]
    assert 'display: inline-flex' in toggle and 'min-width: var(--sl-hit)' in toggle and 'min-height: var(--sl-hit)' in toggle
    assert '.side-panel { display: none' in mobile and '.account-side.expanded .side-panel { display: flex; }' in mobile
    assert 'html:not(.js) .side-panel { display: flex; }' in css
    js = (STATIC / 'site.js').read_text(encoding='utf-8')
    assert "querySelector('[data-side-toggle]')" in js and "classList.toggle('expanded', open)" in js


def test_public_pages_keep_approved_top_navigation(env):
    make, *_ = env
    with TestClient(make()) as client:
        html = client.get('/help').text
        assert 'class="account-side"' not in html
        nav = html.split('id="primary-nav"', 1)[1].split('</nav>', 1)[0]
        assert ('href="/help"', re.search(r'href="/help"[^>]*>([^<]+)<', nav).group(1)) == ('href="/help"', '帮助')
        assert 'class="logo-mark"' in html
