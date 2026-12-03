"""Same upstream artwork, exact version matching, and original-reference fallback."""
from pathlib import Path
import subprocess

from gateway.chat_ui_policy import inject_chat_ui_policy


def test_icon_policy_precedes_application_and_preserves_nonce():
    html = inject_chat_ui_policy('<html><head><script nonce="test">official()</script></head></html>')
    assert html.index('External SVG') < html.index('official()')
    assert '<script id="chatshare-work-policy" nonce="test">' in html
    assert inject_chat_ui_policy(html) == html


def test_real_svg_render_and_unknown_version_fallback():
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(['node', 'tests/composer_icons_browser.cjs'], cwd=root,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"ok":true' in result.stdout


def test_bundled_artwork_is_exact_and_contains_only_passive_paths():
    import hashlib
    import xml.etree.ElementTree as ET
    raw = (Path(__file__).resolve().parents[1] / 'templates/chat_icons/sprites-composer-ece24c50.svg').read_bytes()
    assert hashlib.sha256(raw).hexdigest() == 'ece24c508a79e51decf5870006d04da417b5d6db1936eb97b0d14ac06f7d7a50'
    root = ET.fromstring(raw)
    for node in root.iter():
        assert node.tag.split('}')[-1] in {'svg', 'symbol', 'path'}
        assert set(node.attrib) <= {'id', 'viewBox', 'd'}
