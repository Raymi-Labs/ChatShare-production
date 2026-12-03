"""Four-hop, credential-free website -> isolated Chat host entry."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from urllib.parse import urlencode, urlsplit, quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.routing import APIRoute

from app import app
from gateway import user
from utils import chat_sessions, configs, entitlement_store, store, test_access, promotions
from utils.Logger import logger

FLOW_COOKIE = '__Host-chatshare-flow'
CHAT_COOKIE = '__Host-chatshare-session'
PRIVATE_HEADERS = {'supports-loading-mode': 'credentialed-prerender',
                   'cache-control': 'no-store', 'referrer-policy': 'no-referrer',
                   'x-frame-options': 'DENY', 'content-security-policy': "default-src 'none'; frame-ancestors 'none'"}



class ChatEntryBoundary:
    """Reserve /chat/ before the upstream catch-all; never expose it via CORS."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get('path', '')
        if scope['type'] != 'http' or not path.startswith('/chat/'):
            await self.app(scope, receive, send)
            return

        async def private_send(message):
            if message['type'] == 'http.response.start':
                protected = {key.encode() for key in PRIVATE_HEADERS}
                headers = [(key, value) for key, value in message.get('headers', [])
                           if key.lower() not in protected
                           and not key.lower().startswith(b'access-control-')]
                headers.extend((key.encode(), value.encode()) for key, value in PRIVATE_HEADERS.items())
                message = {**message, 'headers': headers}
            await send(message)

        known = (path in ('/chat/start', '/chat/authorize', '/chat/consume', '/chat/validate')
                 or (path.startswith(('/chat/enter/', '/chat/prepare/')) and len(path.split('/')) == 4))
        if scope['method'] != 'GET' or not known:
            status = 405 if known else 404
            response = JSONResponse({'detail': '无效的聊天入口'}, status_code=status)
            await response(scope, receive, private_send)
            return
        await self.app(scope, receive, private_send)


class PrivateRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def private(request):
            try:
                response = await original(request)
            except HTTPException as exc:
                response = JSONResponse({'detail': exc.detail}, status_code=exc.status_code)
            except RequestValidationError:
                response = JSONResponse({'detail': '无效的聊天入口参数'}, status_code=400)
            except store.StoreError:
                response = JSONResponse({'detail': '聊天入口暂时不可用，请稍后重试'}, status_code=503)
            except Exception as exc:
                logger.error(f'[chat-entry] request failed type={type(exc).__name__}')
                response = JSONResponse({'detail': '聊天入口暂时不可用'}, status_code=500)
            response.headers.update(PRIVATE_HEADERS)
            return response
        return private


router = APIRouter(route_class=PrivateRoute)


def _origins():
    try:
        website = configs.parse_chat_origin(configs.chat_website_origin)
        origins = {tier: configs.parse_chat_origin(configs.chat_origins[tier]) for tier in ('plus', 'pro')}
        if configs.chat_origins.get('free'):
            origins['free'] = configs.parse_chat_origin(configs.chat_origins['free'])
        parent = urlsplit(website).hostname
        if any(urlsplit(value).hostname != tier + '.' + parent for tier, value in origins.items()):
            raise ValueError('invalid subdomain')
        if {tier: urlsplit(origin).netloc for tier, origin in origins.items()} != configs.chat_hosts:
            raise ValueError('inconsistent hosts')
        return website, origins
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(503, '聊天域名尚未配置') from None


def _host(request):
    hosts = request.headers.getlist('host')
    if len(hosts) != 1:
        raise HTTPException(400, '无效的聊天域名')
    return hosts[0]


def _boundary(request, expected_origin, allowed_origins):
    if _host(request) != urlsplit(expected_origin).netloc:
        raise HTTPException(403, '此入口不属于当前域名')
    origins = request.headers.getlist('origin')
    if origins and (len(origins) != 1 or origins[0] not in allowed_origins):
        raise HTTPException(403, '无效的请求来源')
    if request.headers.get('sec-fetch-site') == 'cross-site':
        raise HTTPException(403, '请从官网进入聊天')


def _query(request, *names):
    values = []
    for name in names:
        items = request.query_params.getlist(name)
        if len(items) != 1 or not 1 <= len(items[0]) <= 512:
            raise HTTPException(400, '无效的聊天入口参数')
        values.append(items[0])
    return values


def _device(request):
    email = user._current_email(request)
    sid = user._session_id_of(request)
    device = store.get_user_session(sid) if sid else None
    if (not device or device['email'] != email or device['revoked_at'] is not None
            or not isinstance(device['expires_at'], int) or device['expires_at'] <= int(time.time())):
        raise HTTPException(401, '请重新登录后进入聊天')
    return email, sid


def _paid_entitlement(email, eid):
    result = entitlement_store.list_user_entitlements(email)
    item = next((item for item in result['entitlements'] if item['entitlement_id'] == eid), None)
    if item is None:
        raise HTTPException(404, '未找到此套餐权益')
    return item


def _redirect(origin, path, **query):
    return RedirectResponse(origin + path + ('?' + urlencode(query) if query else ''), status_code=303)


def _entry_proof(sid_digest, eid, host, issued_at):
    # Reuse website signing (including its process-local development key), with
    # a separate domain so this MAC can never be a website login credential.
    message = json.dumps(['chat-repeat-entry-v1', sid_digest, eid, host, issued_at],
                         separators=(',', ':'))
    return user._sign(message)


def _start_redirect(origin, eid, sid):
    issued_at = str(int(time.time()))
    sid_digest = hashlib.sha256(sid.encode('utf-8')).hexdigest()
    signature = _entry_proof(sid_digest, eid, urlsplit(origin).netloc, issued_at)
    proof = '.'.join((issued_at, sid_digest, signature))
    return _redirect(origin, '/chat/start', entitlement_id=eid, entry_proof=proof)


def _verified_entry_device(request, eid, host):
    proofs = request.query_params.getlist('entry_proof')
    if len(proofs) != 1 or len(proofs[0]) > 160:
        return None
    parts = proofs[0].split('.')
    if len(parts) != 3:
        return None
    issued_at, sid_digest, signature = parts
    if (not issued_at.isascii() or not issued_at.isdecimal() or len(issued_at) > 12
            or len(sid_digest) != 64 or len(signature) != 64
            or any(char not in '0123456789abcdef' for char in sid_digest + signature)):
        return None
    if not 0 <= int(time.time()) - int(issued_at) < 60:
        return None
    expected = _entry_proof(sid_digest, eid, host, issued_at)
    return sid_digest if hmac.compare_digest(expected, signature) else None


@router.get('/chat/enter/{entitlement_id}')
async def enter(request: Request, entitlement_id: str):
    website, origins = _origins()
    mirror = next((origin for origin in origins.values()
                   if _host(request) == urlsplit(origin).netloc), None)
    if mirror:
        _boundary(request, mirror, {website, mirror})
        # Restart at the website boundary; no credentials, query or permissions
        # are forwarded and normal website login/entitlement checks still run.
        return _redirect(website, '/chat/enter/' + quote(entitlement_id, safe=''))
    _boundary(request, website, {website})
    email, sid = _device(request)
    from utils import diagnostics
    diagnostics.bind(entitlement_id=entitlement_id)
    if entitlement_id == 'free':
        if 'free' not in origins:
            raise HTTPException(503, '公益车队尚未开放，请稍后再来')
        with chat_sessions._transaction(write=True) as conn:
            live = chat_sessions._live_context(conn, sid, 'free', urlsplit(origins['free']).netloc,
                                               int(time.time()), new_entry=True)
        if not live:
            raise HTTPException(503, '公益车队当前没有可用账号，请稍后再来')
        return _start_redirect(origins['free'], 'free', sid)
    if entitlement_id in test_access.EIDS:
        if not any(item['entry_url'] == '/chat/enter/' + entitlement_id for item in test_access.entries(email)):
            raise HTTPException(403, '测试权限未开通')
        return _start_redirect(origins[test_access.EIDS[entitlement_id]], entitlement_id, sid)
    if entitlement_id in promotions.EIDS:
        tier = promotions.EIDS[entitlement_id]
        with chat_sessions._transaction() as conn:
            live = chat_sessions._live_context(conn, sid, entitlement_id,
                urlsplit(origins[tier]).netloc, int(time.time()), new_entry=True)
        if not live:
            raise HTTPException(403, '活动体验未开启或已到期，请前往福利中心查看')
        return _start_redirect(origins[tier], entitlement_id, sid)
    if entitlement_id == 'trial':
        purpose = request.headers.get('sec-purpose', '') + request.headers.get('purpose', '')
        if any(value in purpose.lower() for value in ('prefetch', 'prerender')):
            return Response(status_code=409)
        tier = chat_sessions.trial_entry_tier(sid)
        if tier is None:
            raise HTTPException(409, '试用暂不可用，请查看试用状态或稍后重试')
        from utils import trial_window
        owner = store.get_user_auth(email, strict=True)
        if not owner or not trial_window.start(email, owner['seed']):
            raise HTTPException(403, '试用已到期，请选购套餐')
        return _start_redirect(origins[tier], 'trial', sid)
    item = _paid_entitlement(email, entitlement_id)
    item = entitlement_store.activate_entitlement(email, item['entitlement_id'])
    if not item or item['status'] != 'active':
        raise HTTPException(409, '当前套餐暂不能进入聊天，请查看套餐状态')
    return _start_redirect(origins[item['tier']], entitlement_id, sid)


@router.get('/chat/start')
async def start(request: Request):
    website, origins = _origins()
    host = _host(request)
    tier = next((tier for tier, origin in origins.items() if urlsplit(origin).netloc == host), None)
    if tier is None:
        raise HTTPException(403, '请使用套餐对应的聊天域名')
    _boundary(request, origins[tier], {website, origins[tier]})
    eid, = _query(request, 'entitlement_id')
    sid_digest = _verified_entry_device(request, eid, host)
    repeat_context = sid_digest and chat_sessions.authorize_repeat_entry(
            request.cookies.get(CHAT_COOKIE, ''), host, eid, sid_digest,
            read_only=request.query_params.get('prepare_only') == '1')
    from utils import diagnostics
    if repeat_context:
        diagnostics.bind(**repeat_context, identity_state='authorized')
        diagnostics.event('entry_session_reused')
        return _redirect(origins[tier], '/')
    diagnostics.failed_session(request.cookies.get(CHAT_COOKIE, ''), host)
    if request.query_params.get('prepare_only') == '1':
        # Background navigation never creates an exchange or nonce. A real
        # click with a current device proof uses the ordinary start flow.
        purpose = request.headers.get('sec-purpose', '') + request.headers.get('purpose', '')
        if any(value in purpose.lower() for value in ('prefetch', 'prerender')):
            return Response(status_code=409)
        if not sid_digest:
            return _redirect(website, '/chat/enter/' + quote(eid, safe=''))
    if ('prerender' in request.headers.get('sec-purpose', '').lower()
            and chat_sessions.authorize_session(request.cookies.get(CHAT_COOKIE, ''), host)):
        # A non-success response cancels speculation. A 204 can be reused by
        # Chrome on the real click, leaving the user on the website forever.
        # Background mode/device switches must never replace a live Chat cookie.
        return Response(status_code=409)
    nonce = secrets.token_urlsafe(32)
    response = _redirect(website, '/chat/authorize', entitlement_id=eid, target_host=host, nonce=nonce)
    response.set_cookie(FLOW_COOKIE, nonce, max_age=60, secure=True, httponly=True, samesite='lax', path='/')
    return response


@router.get('/chat/prepare/{entitlement_id}')
async def prepare(request: Request, entitlement_id: str):
    from gateway import chat_preparation
    website, origins = _origins()
    _boundary(request, website, {website})
    _, sid = _device(request)
    payload = await chat_preparation.prepare(sid, entitlement_id, origins)
    # This proof alone grants nothing: the target requires an existing Chat
    # cookie for the same live device AND entitlement. No cookie is minted here.
    _, origin = chat_preparation.live_account(sid, entitlement_id, origins)
    payload['prepared_url'] = _start_redirect(origin, entitlement_id, sid).headers['location'] + '&prepare_only=1'
    return JSONResponse(payload)


@router.get('/chat/validate')
async def validate(request: Request):
    from gateway import chat_preparation
    _, origins = _origins()
    host = _host(request)
    origin = next((value for value in origins.values() if urlsplit(value).netloc == host), None)
    if origin is None:
        raise HTTPException(403, '无效的聊天域名')
    _boundary(request, origin, {origin})
    expected, = _query(request, 'context')
    secret = request.cookies.get(CHAT_COOKIE, '')
    digest = hashlib.sha256(secret.encode()).hexdigest().encode()
    if not secret or not hmac.compare_digest(digest, expected.encode()):
        raise HTTPException(403, '聊天会话已变化')
    context = chat_sessions.authorize_session(secret, host, new_entry=True)
    from utils import diagnostics
    if context:
        diagnostics.bind(**context, identity_state='authorized')
    else:
        diagnostics.failed_session(secret, host)
    if not context or not chat_preparation.healthy(context):
        raise HTTPException(403, '聊天授权已失效')
    return Response(status_code=204)


@router.get('/chat/authorize')
async def authorize(request: Request):
    website, origins = _origins()
    _boundary(request, website, {website, *origins.values()})
    email, sid = _device(request)
    eid, host, nonce = _query(request, 'entitlement_id', 'target_host', 'nonce')
    if eid == 'free':
        if 'free' not in origins:
            raise HTTPException(503, '公益车队尚未开放，请稍后再来')
        item = {'tier': 'free'}
    elif eid in test_access.EIDS:
        item = {'tier': test_access.EIDS[eid]}
    elif eid in promotions.EIDS:
        item = {'tier': promotions.EIDS[eid]}
    elif eid == 'trial':
        tier = chat_sessions.trial_entry_tier(sid)
        if tier is None:
            raise HTTPException(403, '试用授权已失效，请重新进入')
        item = {'tier': tier}
    else:
        item = _paid_entitlement(email, eid)
    if host != urlsplit(origins[item['tier']]).netloc:
        raise HTTPException(403, '套餐与聊天域名不符')
    code = chat_sessions.issue_exchange(sid, eid, host, nonce)
    if code is None:
        raise HTTPException(403, '聊天授权已失效，请重新进入')
    return _redirect(origins[item['tier']], '/chat/consume', code=code)


@router.get('/chat/consume')
async def consume(request: Request):
    website, origins = _origins()
    host = _host(request)
    origin = next((origin for origin in origins.values() if urlsplit(origin).netloc == host), None)
    if origin is None:
        raise HTTPException(403, '无效的聊天域名')
    _boundary(request, origin, {website, origin})
    code, = _query(request, 'code')
    nonce = request.cookies.get(FLOW_COOKIE, '')
    secret = chat_sessions.consume_exchange(code, host, nonce)
    if secret is None:
        raise HTTPException(403, '聊天授权已失效，请重新进入')
    response = _redirect(origin, '/')
    response.set_cookie(CHAT_COOKIE, secret, secure=True, httponly=True, samesite='lax', path='/')
    response.delete_cookie(FLOW_COOKIE, path='/', secure=True, httponly=True, samesite='lax')
    return response


app.include_router(router)
