"""Continue owned welfare conversations under a live paid authorization.

No account is reassigned and no conversation owner is rewritten. Selection is
request-local; an expired paid cookie never reaches this module's HTTP path.
"""
from dataclasses import replace
import hashlib
import json
import re
from urllib.parse import urlsplit, parse_qs

from fastapi import HTTPException
from utils import store


def eligible(context):
    return bool(context and not (context.is_trial or context.is_free or context.is_promotion))


def sources(context):
    if not eligible(context):
        return {}
    with store._connect() as conn:
        row = conn.execute('SELECT seed FROM user_auth WHERE user_id=? AND status=?',
                           (context.user_id, 'active')).fetchone()
    if not row:
        return {}
    tiers = ('plus', 'pro') if context.tier == 'pro' else ('plus',)
    owners = {row[0]: 'trial'}
    owners.update({'chat:' + hashlib.sha256((context.user_id + ':promotion-' + tier).encode()).hexdigest():
                   'promotion-' + tier for tier in tiers})
    return owners


def legacy_rows(context):
    owners = sources(context)
    if not owners:
        return []
    tiers = ('plus', 'pro') if context.tier == 'pro' else ('plus',)
    with store._connect() as conn:
        rows = conn.execute('''SELECT c.conv_id,c.seed,c.account,c.title,c.create_time,c.update_time,
            c.is_archived,a.plan_type,a.status FROM conversations c JOIN accounts a ON a.account_id=c.account
            WHERE c.is_visible=1 AND c.seed IN (''' + ','.join('?' for _ in owners) + ''')
            AND a.plan_type IN (''' + ','.join('?' for _ in tiers) + ') ORDER BY c.update_time DESC',
            (*owners, *tiers)).fetchall()
    return [dict(id=r[0], owner=r[1], account=r[2], title=r[3], create_time=r[4], update_time=r[5],
                 is_archived=bool(r[6]), tier=r[7], status=r[8], source=owners[r[1]]) for r in rows]


def select(context, cid):
    if not cid or not eligible(context):
        return context
    row = next((r for r in legacy_rows(context) if r['id'] == cid), None)
    if row is None:
        return context
    if row['status'] != 'healthy':
        raise HTTPException(503, '这条试用会话的原账号暂不可用，请使用新对话；旧记录不会自动迁移。')
    from utils.promotion_pool import purpose
    with store._connect() as conn:
        if row['account'] != context.account_id and purpose(conn, row['account']) != 'benefits':
            raise HTTPException(409, '原试用账号已停止提供福利服务，请使用当前套餐新建对话。')
    return replace(context, account_id=row['account'], tier=row['tier'],
                   source_owner=row['owner'], source_conversation_id=cid,
                   source_entitlement_id=row['source'])


def page_id(path):
    match = re.fullmatch(r'/c/([0-9a-fA-F-]{36})(?:\.data)?/?', path)
    return match[1] if match else ''


async def request_context(context, scope, receive):
    """Explicit request parent wins; new-turn null overrides the referring page."""
    path = scope.get('path', '')
    headers = dict(scope.get('headers', []))
    query = parse_qs(scope.get('query_string', b'').decode('latin1'))
    cid = page_id(path)
    match = re.match(r'/backend-(?:api|alt)/conversations?/(?:id/)?([0-9a-fA-F-]{36})(?:/|$)', path)
    if match:
        cid = match[1]
    parent = query.get('conversation_id', [''])[0]
    if parent:
        cid = parent
    normalized = path.replace('/backend-alt/', '/backend-api/', 1)
    is_turn = normalized in ('/backend-api/conversation', '/backend-api/f/conversation')
    body_read = (scope.get('method') in ('POST', 'PATCH', 'PUT') and
                 b'application/json' in headers.get(b'content-type', b'') and
                 (normalized.startswith('/backend-api/')))
    explicit = bool(cid)
    replay = receive
    if body_read:
        messages = []
        chunks = []
        while True:
            message = await receive()
            messages.append(message)
            chunks.append(message.get('body', b''))
            if not message.get('more_body', False):
                break
        index = 0
        async def replay():
            nonlocal index
            if index < len(messages):
                result = messages[index]
                index += 1
                return result
            return await receive()
        try:
            body = json.loads(b''.join(chunks))
        except (ValueError, UnicodeDecodeError):
            body = None
        if isinstance(body, dict) and ('conversation_id' in body or is_turn):
            value = body.get('conversation_id')
            if cid and value and value != cid:
                raise HTTPException(404, 'Conversation not found')
            cid = value if isinstance(value, str) else ''
            explicit = True
    # Account-scoped calls such as uploads and bootstrap must follow the page.
    # A fresh homepage never inherits the old page's Referer (New chat).
    if not explicit and not cid and path.startswith(('/backend-', '/api/', '/chatshare/')):
        hint = headers.get(b'x-chatshare-conversation', b'').decode('latin1')
        ref = urlsplit(headers.get(b'referer', b'').decode('latin1'))
        if not hint and ref.netloc == headers.get(b'host', b'').decode('latin1'):
            hint = page_id(ref.path)
        cid = hint
    return select(context, cid), replay


def paid_users_on_account(conn, account_id, now):
    """Prevent converting a welfare account into a formal/exclusive vehicle
    while paying users retain continuation access. Count users, not sessions.
    """
    from gateway.chat_access import ChatAccess
    from utils.entitlement_store import _project
    owners = {r[0] for r in conn.execute('SELECT DISTINCT seed FROM conversations '
                                       'WHERE account=? AND is_visible=1', (account_id,))}
    if not owners:
        return set()
    account = conn.execute('SELECT plan_type FROM accounts WHERE account_id=?', (account_id,)).fetchone()
    if not account:
        return set()
    result = set()
    for uid, email, seed, status in conn.execute("SELECT user_id,email,seed,status FROM user_auth WHERE status='active'"):
        possible = {seed, 'chat:' + hashlib.sha256((uid + ':promotion-' + account[0]).encode()).hexdigest()}
        if not owners.intersection(possible):
            continue
        grants = _project(conn, email, (uid, seed, status), now)['entitlements']
        if any(e['status'] == 'active' and (e['tier'] == account[0] or e['tier'] == 'pro') for e in grants):
            result.add(uid)
    return result


def browser_config(context):
    """Only local conversation IDs and opaque routing groups reach the browser."""
    from gateway.chat_access import authorization_context
    base = authorization_context() or context
    rows = legacy_rows(base)
    groups = {r['id']: hashlib.sha256((r['owner'] + ':' + r['account']).encode()).hexdigest()[:16] for r in rows}
    return {'routes': groups, 'active': groups.get(context.source_conversation_id, ''),
            'legacy': context.is_continuation, 'tier': context.tier}


def bind_socket(reference, context):
    if not context.is_continuation:
        return
    from utils import chat_sessions
    digest = chat_sessions._digest(reference)
    with store._WRITE_LOCK, store._connect() as conn:
        conn.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)',
                     ('continuation.socket.' + digest, context.source_conversation_id))
        conn.execute("DELETE FROM meta WHERE key LIKE 'continuation.socket.%' AND "
                     "substr(key,21) NOT IN (SELECT reference_digest FROM chat_socket_refs)")


def socket_parent(reference, secret, host):
    from utils import chat_sessions
    if chat_sessions.resolve_socket_reference(reference, secret, host) is None:
        return ''
    with store._connect() as conn:
        row = conn.execute('SELECT value FROM meta WHERE key=?',
                           ('continuation.socket.' + chat_sessions._digest(reference),)).fetchone()
    return row[0] if row else ''
