"""Renderer details complement browser behavior in the protected TC-001 suite."""
from html.parser import HTMLParser

from gateway.chat_ui_policy import inject_chat_ui_policy


class Tags(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.tags = []
        self.feed(source)

    def handle_starttag(self, tag, attributes):
        self.tags.append((tag, dict(attributes)))


def test_injection_precedes_upstream_script_and_reuses_escaped_nonce():
    source = '<!doctype html><html><HEAD><script nonce="a&amp;b&quot;c">upstream()</script></HEAD></html>'
    result = inject_chat_ui_policy(source)
    scripts = [attrs for tag, attrs in Tags(result).tags if tag == 'script']
    assert scripts[0]['id'] == 'chatshare-work-policy'
    assert scripts[0]['nonce'] == scripts[1]['nonce'] == 'a&b"c'
    assert next(attrs for tag, attrs in Tags(result).tags if tag == 'style')['nonce'] == 'a&b"c'
    assert source.split('<HEAD>')[1] in result


def test_duplicate_injection_is_idempotent():
    once = inject_chat_ui_policy('<html><head></head><body>Draft</body></html>')
    assert inject_chat_ui_policy(once) == once
    assert once.count('id="chatshare-work-policy"') == 1


def test_fixture_without_head_preserves_content_and_does_not_invent_nonce():
    result = inject_chat_ui_policy('<main>Existing draft</main>')
    assert result.endswith('<main>Existing draft</main>')
    assert all('nonce' not in attrs for tag, attrs in Tags(result).tags if tag in ('script', 'style'))
