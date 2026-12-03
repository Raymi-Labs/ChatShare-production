"""Read-only website preparation; only public asset paths leave the server."""
from html.parser import HTMLParser
import re
import time
from urllib.parse import urlsplit

from fastapi import HTTPException

from chatgpt.fp import get_fp
from gateway import frontend_sync
from utils import chat_sessions, resp_cache, store


class _Assets(HTMLParser):
    def __init__(self, origin):
        super().__init__()
        self.origin = origin
        self.assets = []
        self.seen = set()

    def add(self, value):
        if not isinstance(value, str) or len(self.assets) >= 256:
            return
        try:
            parsed = urlsplit(value)
        except ValueError:
            return
        if (parsed.query or parsed.fragment or parsed.username or parsed.password
                or (parsed.netloc and parsed.netloc not in
                    ('cdn.oaistatic.com', urlsplit(self.origin).netloc))
                or parsed.scheme not in ('', 'https')
                or not resp_cache.public_asset_path(parsed.path)):
            return
        url = self.origin + '/' + parsed.path.lstrip('/')
        if url not in self.seen:
            self.seen.add(url)
            self.assets.append(url)

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == 'script':
            self.add(values.get('src'))
        elif tag == 'link' and values.get('rel') in ('stylesheet', 'modulepreload', 'preload', 'icon'):
            self.add(values.get('href'))


def public_assets(document, origin):
    parser = _Assets(origin)
    parser.feed(document)
    # The official module manifest also contains quoted dependency paths.
    for match in re.finditer(r'''["']((?:https://cdn\.oaistatic\.com)?/(?:cdn/)?assets/[^"'\s<>]+)["']''', document):
        parser.add(match.group(1))
    from gateway.chat_module_hints import chinese_dependencies
    for path in chinese_dependencies(urlsplit(url).path for url in parser.assets):
        parser.add(path)
    # Favicons must not consume the budget before code/styles needed to type.
    return sorted(parser.assets, key=lambda url: not url.endswith(('.js', '.css')))


def live_account(sid, eid, origins):
    """Resolve an already available entry without activation or seat allocation."""
    # Free new-entry resolution may create/replace a sticky mount. Speculation
    # only reads its existing healthy mount; the real click owns allocation.
    with chat_sessions._transaction() as conn:
        for origin in origins.values():
            live = chat_sessions._live_context(conn, sid, eid, urlsplit(origin).netloc,
                                               int(time.time()), new_entry=eid != 'free')
            if live:
                context = live[0]
                row = conn.execute('SELECT token,status,plan_type FROM accounts WHERE account_id=?',
                                   (context['account_id'],)).fetchone()
                if row and row[1:] == ('healthy', context['tier']):
                    return row[0], origin
    raise HTTPException(409, '当前聊天入口暂不能准备')


async def prepare(sid, eid, origins):
    token, origin = live_account(sid, eid, origins)
    started = store.get_account_snapshot(token=token)
    access_token = await frontend_sync.verified_access_token(token)
    if not access_token:
        # The normal root path uses the same verifier on a cold process.
        from chatgpt.authorization import verify_token
        access_token = await verify_token(token)
    if not access_token:
        raise HTTPException(409, '聊天上下文尚未就绪')
    # Verification can refresh HTML and rotate ST. Reuse the resulting current
    # context instead of forcing a second upstream fetch with the retired token.
    token, access_token = frontend_sync.current_frontend_request(started, token, access_token)
    html = await frontend_sync.get_frontend_template(token, access_token, get_fp(token).copy())
    if not html:
        raise HTTPException(409, '聊天上下文尚未就绪')
    return {'assets': public_assets(html, origin)}


def healthy(context):
    account = store.get_account_snapshot(account_id=context['account_id'])
    return bool(account and account['status'] == 'healthy' and account['plan_type'] == context['tier'])
