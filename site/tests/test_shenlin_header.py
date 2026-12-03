"""Small-screen header: 登录 / account avatar stay one line and >= 44px; 公益站 gives way first.

Static checks on shenlin.css (the browser measurement lives in
tests/commercial_acceptance/brand_browser.cjs, which asserts the same rule at 320/360/375/390/430px).
"""
import re
from pathlib import Path

CSS = (Path(__file__).resolve().parents[1] / 'chatshare_site' / 'static' / 'shenlin.css').read_text(encoding='utf-8')


def _media(max_width):
    m = re.search(r'@media \(max-width: %dpx\) \{(.*?)\n\}' % max_width, CSS, re.S)
    assert m, f'missing @media (max-width: {max_width}px) block'
    return m.group(1)


def _rule(block, selector):
    m = re.search(re.escape(selector) + r'\s*\{([^}]*)\}', block)
    assert m, f'missing rule {selector}'
    return m.group(1)


def test_login_and_avatar_never_shrink_or_wrap_on_small_screens():
    block = _media(480)
    login = _rule(block, '.site-header .login-link')
    assert 'flex: 0 0 auto' in login and 'white-space: nowrap' in login
    assert 'min-width: var(--sl-hit)' in login and 'min-height: var(--sl-hit)' in login
    assert 'flex: 0 0 auto' in _rule(block, '.site-header .account-menu, .site-header .nav-toggle')
    avatar = _rule(block, '.account-menu summary')
    assert 'width: var(--sl-hit)' in avatar and 'height: var(--sl-hit)' in avatar


def test_public_entry_gives_way_first():
    entry = _rule(_media(480), '.site-header .public-entry')
    assert 'flex: 0 1 auto' in entry and 'min-width: 0' in entry and 'white-space: normal' in entry


def test_small_screen_rules_come_after_the_generic_header_rules():
    # Same-specificity rules must win over `.site-header .public-entry { padding: 10px 20px }`.
    assert CSS.index('@media (max-width: 480px)') > CSS.index('.site-header .public-entry { border:')
