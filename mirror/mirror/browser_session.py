"""Keep browser workspace hints consistent with the authenticated document.

These hints are not credentials. The upstream cookie jar and seat authority
remain server-side; incoming browser values never select the upstream account.
"""
from html.parser import HTMLParser
import json
from urllib.parse import quote


class _Bootstrap(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.active = False
        self.parts = []
        self.count = 0

    def handle_starttag(self, tag, attrs):
        if tag == 'script' and dict(attrs).get('id') == 'client-bootstrap':
            self.count += 1
            self.active = True

    def handle_endtag(self, tag):
        if tag == 'script':
            self.active = False

    def handle_data(self, data):
        if self.active:
            self.parts.append(data)


def context(raw: bytes) -> dict[str, str | None] | None:
    """Read only the official document's context; never infer a signed-in state."""
    if b'client-bootstrap' not in raw:
        return None
    parser = _Bootstrap()
    try:
        parser.feed(raw.decode('utf-8'))
        if parser.count != 1:
            return None
        value = json.loads(''.join(parser.parts))
        if not isinstance(value, dict) or value.get('authStatus') != 'logged_in':
            return None
        ctx = value.get('sessionCookieContext')
        if not isinstance(ctx, dict):
            return None
        account, epoch = ctx.get('account'), ctx.get('epoch')
        if any(v is not None and (not isinstance(v, str) or len(v) > 256)
               for v in (account, epoch)):
            return None
        return {'_account': account if account is not None else 'personal',
                'oai-client-session-epoch': epoch}
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None


def attach(response, hints: dict[str, str | None]) -> None:
    for name, value in hints.items():
        if value is None:
            response.delete_cookie(name, path='/', secure=True, samesite='lax')
        else:
            # Official code uses decodeURIComponent when reading these hints.
            response.set_cookie(name, quote(value, safe=''), path='/',
                                secure=True, httponly=False, samesite='lax')
