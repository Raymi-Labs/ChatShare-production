"""Request-local paid Chat authorization; no legacy seed/account mutation.

The context lasts through the ASGI response (including streams) and is reset in
finally. AnyIO thread helpers inherit ContextVars; detached work must explicitly
reauthorize rather than retaining this request's authorization snapshot.
"""
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import sqlite3
from datetime import datetime, timezone
from urllib.parse import urlsplit

from fastapi import HTTPException
from starlette.requests import Request, HTTPConnection
from starlette.responses import JSONResponse, RedirectResponse

from utils import chat_sessions, configs, store
from utils import diagnostics


@dataclass(frozen=True)
class ChatAccess:
    user_id: str
    entitlement_id: str
    tier: str
    account_id: str
    generation: int
    source_owner: str = ''
    source_conversation_id: str = ''
    source_entitlement_id: str = ''

    @property
    def is_continuation(self):
        return bool(self.source_owner and self.source_conversation_id)

    @property
    def is_welfare_continuation(self):
        base = authorization_context()
        return self.is_continuation and (base is None or self.account_id != base.account_id)

    @property
    def is_trial(self):
        return self.entitlement_id == 'trial'

    @property
    def is_free(self):
        return self.entitlement_id == 'free'

    @property
    def is_test(self):
        from utils.test_access import EIDS
        return self.entitlement_id in EIDS

    @property
    def is_promotion(self):
        from utils.promotions import EIDS
        return self.entitlement_id in EIDS

    @property
    def owner(self):
        if self.source_owner:
            return self.source_owner
        if self.is_trial:
            with store._connect() as conn:
                row = conn.execute('SELECT seed FROM user_auth WHERE user_id=? AND status=?',
                                   (self.user_id, 'active')).fetchone()
            if not row:
                raise HTTPException(401, 'Trial identity unavailable')
            return row[0]
        return 'chat:' + hashlib.sha256(
            (self.user_id + ':' + self.entitlement_id).encode()).hexdigest()


_current: ContextVar[ChatAccess | None] = ContextVar('chat_access', default=None)
_authorization: ContextVar[ChatAccess | None] = ContextVar('chat_authorization', default=None)


def authorization_context():
    return _authorization.get()


def current() -> ChatAccess | None:
    return _current.get()


def browser_owner(request):
    context = current()
    return context.owner if context else request.cookies.get('token', '').strip()


def credential():
    context = current()
    if context is None:
        raise HTTPException(401, 'Chat session required')
    try:
        with store._connect() as conn:
            row = conn.execute('SELECT token,status,plan_type FROM accounts WHERE account_id=?',
                               (context.account_id,)).fetchone()
    except sqlite3.Error:
        raise HTTPException(503, 'Chat account unavailable') from None
    if not row or row[1] != 'healthy' or row[2] != context.tier:
        raise HTTPException(403, 'Chat account unavailable')
    return row[0]


def history():
    """Only current entitlement/account history; stable IDs survive key rotation."""
    context = current()
    if context is None:
        return []
    base = authorization_context() or context
    with store._connect() as conn:
        rows = conn.execute('''SELECT conv_id,title,create_time,update_time,is_archived FROM conversations
            WHERE seed=? AND account=? AND is_visible=1 ORDER BY update_time DESC''',
            (base.owner, base.account_id)).fetchall()
    result = [dict(id=row[0], title=row[1], create_time=row[2], update_time=row[3],
                 account=base.account_id, is_archived=bool(row[4])) for row in rows]
    from gateway.history_continuity import legacy_rows
    known = {row['id'] for row in result}
    for row in legacy_rows(authorization_context() or context):
        if row['id'] not in known:
            result.append({**row, 'title': '【试用】' + (row['title'] or '未命名对话')})
    return sorted(result, key=lambda row: str(row.get('update_time') or ''), reverse=True)


def history_entry(owner):
    from utils import globals
    context = current()
    if context and owner == context.owner:
        return {'conversations': [row['id'] for row in history()]}
    return globals.seed_map.get(owner) or {}


def save_conversation(owner, conversation_id, title, stamp):
    context = current()
    if context is None or owner != context.owner:
        return False
    # A newly generated ID can be claimed once. A foreign historical ID can
    # never be adopted by a late stream, even across independent workers.
    with store._WRITE_LOCK, store._connect() as conn:
        from utils import retention_cleanup
        conn.execute('BEGIN IMMEDIATE')
        if not retention_cleanup.may_register(conn, conversation_id):
            return False
        result = conn.execute('''INSERT INTO conversations
            (conv_id,seed,account,title,create_time,update_time) VALUES (?,?,?,?,?,?)
            ON CONFLICT(conv_id) DO UPDATE SET
                title=COALESCE(excluded.title,conversations.title),update_time=excluded.update_time
            WHERE conversations.seed=excluded.seed AND conversations.account=excluded.account
                AND conversations.is_visible=1''',
            (conversation_id, owner, context.account_id, title, stamp, stamp))
        if result.rowcount == 1:
            retention_cleanup.register_conversation(conn, context, conversation_id)
        return result.rowcount == 1


def conversation_metadata(payload):
    """Persist only sidebar fields, never owner/account keys from request JSON."""
    if not isinstance(payload, dict):
        raise HTTPException(400, 'Invalid conversation update')
    result = {}
    for key in ('title', 'is_archived', 'is_visible'):
        if key not in payload:
            continue
        value = payload[key]
        if (key == 'title' and not isinstance(value, str)) or (
                key != 'title' and type(value) is not bool):
            raise HTTPException(400, 'Invalid conversation update')
        result[key] = value
    return result


def update_conversation(conversation_id, metadata):
    """Apply only an acknowledged upstream change to this visible owned row.

    Deletion is a visibility tombstone; owner and account are immutable. A late
    response cannot restore deleted history or mutate another entitlement.
    """
    context = current()
    if context is None or not metadata:
        return False
    fields = conversation_metadata(metadata)
    if not fields:
        return False
    try:
        with store._WRITE_LOCK, store._connect() as conn:
            assignments = ','.join(key + '=?' for key in fields)
            result = conn.execute('UPDATE conversations SET ' + assignments + ',update_time=? '
                'WHERE conv_id=? AND seed=? AND account=? AND is_visible=1',
                (*fields.values(), datetime.now(timezone.utc).isoformat(), conversation_id,
                 context.owner, context.account_id))
            return result.rowcount == 1
    except sqlite3.Error:
        raise HTTPException(503, 'Conversation metadata temporarily unavailable') from None


class ChatAccessBoundary:
    """Exact configured Host and opaque cookie govern every Chat HTTP request.

    The website remains separate. Exchange routes have their own boundary.
    Connector anonymous static surfaces retain the existing public middleware;
    no connector host receives paid Chat credentials. The paid socket relay owns
    message-level and idle authorization checks after this handshake gate.
    """
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] not in ('http', 'websocket') or not configs.chat_hosts:
            await self.app(scope, receive, send)
            return
        headers = scope.get('headers', [])
        hosts = [value.decode('latin1') for key, value in headers if key.lower() == b'host']
        host = hosts[0] if len(hosts) == 1 else ''
        website = urlsplit(configs.chat_website_origin).netloc
        tier = next((key for key, value in configs.chat_hosts.items() if value == host), None)
        path = scope.get('path', '')
        from gateway.reverseProxy import is_connector_host, connector_site_host
        connector = is_connector_host(host) and connector_site_host(host) in configs.chat_hosts.values()
        if scope['type'] == 'websocket':
            from gateway.ws_relay import RELAY_PATH_PREFIX
            connection = HTTPConnection(scope)
            origins = connection.headers.getlist('origin')
            allowed_origins = []
            if tier is not None:
                parent = urlsplit(configs.chat_origins[tier])
                allowed_origins = [configs.chat_origins[tier],
                    f'{parent.scheme}://connector-openai-deep-research.{parent.netloc}']
            if (tier is None or not path.startswith(RELAY_PATH_PREFIX + '/ref/')
                    or len(origins) != 1 or origins[0] not in allowed_origins):
                diagnostics.bind(reason='socket_origin_or_path_rejected')
                await send({'type': 'websocket.close', 'code': 1008})
                return
            try:
                context = chat_sessions.authorize_session(
                    connection.cookies.get('__Host-chatshare-session', ''), host)
            except store.StoreError:
                context = None
            if context is None:
                diagnostics.failed_session(connection.cookies.get('__Host-chatshare-session', ''), host)
                diagnostics.bind(reason='socket_session_rejected')
                await send({'type': 'websocket.close', 'code': 1008})
                return
            base = ChatAccess(**context)
            diagnostics.identity(base)
            from gateway.history_continuity import select, socket_parent
            try:
                selected = select(base, socket_parent(path.rsplit('/', 1)[-1],
                    connection.cookies.get('__Host-chatshare-session', ''), host))
            except HTTPException:
                diagnostics.bind(reason='socket_history_rejected')
                await send({'type': 'websocket.close', 'code': 1008})
                return
            auth_token = _authorization.set(base)
            token = _current.set(selected)
            diagnostics.identity(selected)
            try:
                await self.app(scope, receive, send)
            finally:
                _current.reset(token)
                _authorization.reset(auth_token)
            return
        # Website pages must never render on a Chat origin. In particular, a
        # relative Dashboard link on an error page used to create a second
        # login on free.*, whose /chat/enter link then failed the host boundary.
        website_pages = {'/dashboard', '/signin', '/register', '/store', '/checkout',
                         '/wallet', '/usage', '/benefits', '/announcements', '/account',
                         '/forgot-password', '/reset-password', '/verify-email'}
        if tier is not None and path.rstrip('/') in website_pages:
            if scope['method'] not in ('GET', 'HEAD'):
                response = JSONResponse({'detail': '请在官网完成此操作'}, status_code=403)
            else:
                query = scope.get('query_string', b'').decode('latin1')
                target = configs.chat_website_origin.rstrip('/') + path + ('?' + query if query else '')
                response = RedirectResponse(target, status_code=303)
            response.headers.update({'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})
            await response(scope, receive, send)
            return
        if tier is not None and path.rstrip('/') in ('/login', '/logout', '/auth/logout', '/api/auth/signout'):
            from gateway.account_surface import account_surface_response
            response = account_surface_response(path, scope['method'])
            if response is not None:
                await response(scope, receive, send)
                return
        if path.startswith('/chat/') and (tier or host == website):
            await self.app(scope, receive, send)
            return
        if connector:
            if scope['method'] not in ('GET', 'HEAD'):
                await JSONResponse({'detail': 'Forbidden'}, status_code=403)(scope, receive, send)
            else:
                await self.app(scope, receive, send)
            return
        if host == website:
            # Legacy browser credentials cannot bypass the selected Chat host.
            legacy_chat = (path.startswith(('/backend-api/', '/backend-alt/', '/c/', '/api/auth/', '/ws', '/g/'))
                           or path in ('/api/account-status', '/api/switch-account')
                           or (path == '/' and b'token=' in scope.get('query_string', b'')))
            if not legacy_chat:
                await self.app(scope, receive, send)
                return
        if tier is None:
            await JSONResponse({'detail': 'Chat host required'}, status_code=403)(scope, receive, send)
            return
        # CDN files are public and versioned. Applying the private response
        # policy here disabled browser caching for the entire official app.
        from utils.resp_cache import public_asset_path
        if scope['method'] in ('GET', 'HEAD') and public_asset_path(path):
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        origins = request.headers.getlist('origin')
        if ((scope['method'] not in ('GET', 'HEAD') and origins != [configs.chat_origins[tier]])
                or (origins and origins != [configs.chat_origins[tier]])):
            diagnostics.failed_session(request.cookies.get('__Host-chatshare-session', ''), host)
            diagnostics.bind(reason='chat_origin_rejected')
            await JSONResponse({'detail': 'Invalid Chat origin'}, status_code=403)(scope, receive, send)
            return
        try:
            context = chat_sessions.authorize_session(
                request.cookies.get('__Host-chatshare-session', ''), host)
        except store.StoreError:
            diagnostics.bind(reason='authorization_store_unavailable')
            await JSONResponse({'detail': 'Chat authorization unavailable'}, status_code=503)(scope, receive, send)
            return
        if context is None:
            diagnostics.failed_session(request.cookies.get('__Host-chatshare-session', ''), host)
            diagnostics.bind(reason='chat_session_rejected')
            await JSONResponse({'detail': 'Chat session required'}, status_code=401)(scope, receive, send)
            return
        base = ChatAccess(**context)
        diagnostics.identity(base)
        from gateway.history_continuity import request_context
        try:
            selected, receive = await request_context(base, scope, receive)
        except HTTPException as exc:
            diagnostics.bind(reason='history_context_rejected')
            if path.startswith('/c/') and scope['method'] == 'GET':
                from html import escape
                from starlette.responses import HTMLResponse
                response = HTMLResponse('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
                    '<meta name="viewport" content="width=device-width,initial-scale=1">'
                    '<title>试用历史暂不可用</title><main style="max-width:560px;margin:12vh auto;padding:24px;font:16px/1.7 system-ui">'
                    '<h1>这条试用历史暂不可用</h1><p>' + escape(str(exc.detail)) + '</p>'
                    '<a href="/">使用当前套餐新建对话</a></main></html>', status_code=exc.status_code,
                    headers={'Cache-Control': 'no-store'})
            else:
                response = JSONResponse({'detail': exc.detail}, status_code=exc.status_code,
                                        headers={'Cache-Control': 'no-store'})
            await response(scope, receive, send)
            return
        auth_token = _authorization.set(base)
        token = _current.set(selected)
        diagnostics.identity(selected)

        async def private_send(message):
            if message['type'] == 'http.response.start':
                values = [(key, value) for key, value in message.get('headers', [])
                          if key.lower() != b'cache-control' and not key.lower().startswith(b'access-control-')]
                values.append((b'cache-control', b'no-store'))
                message = {**message, 'headers': values}
            await send(message)

        try:
            try:
                credential()  # Reject unhealthy/deleted/mismatched accounts before routing.
            except HTTPException as exc:
                diagnostics.bind(reason='account_credential_unavailable')
                await JSONResponse({'detail': exc.detail}, status_code=exc.status_code)(scope, receive, private_send)
                return
            from gateway.account_surface import account_surface_response
            response = account_surface_response(path, scope['method'])
            if response is not None:
                diagnostics.bind(reason='account_surface_policy')
                await response(scope, receive, private_send)
                return
            await self.app(scope, receive, private_send)
        finally:
            _current.reset(token)
            _authorization.reset(auth_token)
