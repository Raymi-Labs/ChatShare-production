"""Keep shared Chat users out of the upstream account's management surface.

The website owns plans, settings, help and signout. Chat logout is navigation
back to that website, not revocation of either the owner or website session.
"""
import json
import time
from fastapi import HTTPException
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse
from html import escape
from utils import configs


def dashboard_url():
    return configs.chat_website_origin.rstrip('/') + '/dashboard'


SHARED_PAGES = ('projects', 'health', 'scheduled', 'plugins', 'sites', 'library', 'images', 'gpts', 'g')
SHARED_API_PREFIXES = ('/backend-api/gizmos', '/public-api/gizmos', '/backend-api/projects',
    '/backend-api/health', '/backend-api/tasks', '/backend-api/schedules',
    '/backend-api/ps', '/backend-api/plugins', '/backend-api/connectors',
    '/backend-api/websites', '/backend-api/files/library', '/backend-api/library',
    '/backend-api/images/init', '/backend-api/images/bootstrap',
    '/backend-api/my/recent/uploaded_images', '/backend-api/aip/connectors',
    '/backend-api/user_system_messages')


def is_exclusive():
    from gateway import chat_access
    from utils import seat_store, store
    context = chat_access.current()
    if context is None or context.is_trial or context.is_free or context.is_continuation:
        return False
    with store._connect() as conn:
        if context.is_test:
            from utils import test_access
            grant = test_access.live(conn, context.user_id, context.entitlement_id, int(time.time()))
            return bool(grant and test_access.mode(context.entitlement_id) == 'solo'
                        and test_access.EIDS[context.entitlement_id] == context.tier
                        and (grant.account_id, grant.generation) == (context.account_id, context.generation))
        seat = seat_store.get(conn, context.entitlement_id)
        owner = conn.execute('SELECT user_id,tier FROM user_entitlements WHERE entitlement_id=?',
                             (context.entitlement_id,)).fetchone()
    return bool(seat and not seat.released and seat.density == 'solo'
                and seat.account_id == context.account_id and seat.generation == context.generation
                and owner == (context.user_id, context.tier))


def unavailable_page():
    return HTMLResponse('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<title>功能暂不可用 · Chat-Share</title><main style="max-width:540px;margin:15vh auto;padding:24px;font:16px/1.7 system-ui">'
        '<h1>此功能暂不包含在拼车服务中</h1><p>你仍可使用聊天、搜索、深度研究、生图与文件上传。</p>'
        '<a href="/">返回聊天</a> · <a href="' + escape(dashboard_url(), quote=True) + '">Dashboard</a></main></html>',
        status_code=403, headers={'Cache-Control':'no-store'})


def account_surface_response(path: str, method: str):
    path = '/' + path.strip('/')
    if path in ('/login', '/logout', '/auth/logout', '/api/auth/signout'):
        headers = {'Cache-Control': 'no-store'}
        if path == '/api/auth/signout' and method == 'POST':
            return JSONResponse({'url': dashboard_url()}, headers=headers)
        return RedirectResponse(dashboard_url(), status_code=303, headers=headers)

    # Read-only session/settings/account-check data is needed to bootstrap Chat.
    # No browser is allowed to manage the shared owner's account or billing.
    family = path.replace('/backend-alt/', '/backend-api/', 1)
    exclusive = is_exclusive()
    # The official composer resolves its built-in research tool through this
    # read-only catalog entry. Blocking the entire plugin catalog also breaks
    # Deep research; this exception grants no personal connector management.
    if (method in ('GET', 'HEAD') and family ==
            '/backend-api/ps/plugins/canonical-app/connector_openai_deep_research'):
        return None
    page = path.split('/')[1].removesuffix('.data')
    if not exclusive and (page in SHARED_PAGES or any(
            family == prefix or family.startswith(prefix + '/') for prefix in SHARED_API_PREFIXES)
            or (family == '/backend-api/files' and method in ('GET', 'HEAD'))):
        return unavailable_page() if page in SHARED_PAGES else JSONResponse(
            {'detail':'此功能暂不包含在拼车服务中'},status_code=403,headers={'Cache-Control':'no-store'})
    blocked = (
        page in ('pricing', 'upgrade', 'auth')
        or (not exclusive and page in ('settings', 'help', 'profile', 'personalization'))
        or (path.startswith('/api/auth/') and path != '/api/auth/session')
        or (family.split('/')[1:3] in (['backend-api', 'payments'], ['backend-api', 'subscriptions'])
            and not (path == '/backend-api/subscriptions' and method == 'GET'))
        or (family.startswith('/backend-api/accounts/')
            and not (method in ('GET', 'HEAD') and (family.startswith('/backend-api/accounts/check/') or family == '/backend-api/accounts/optimized/check')))
        or (not exclusive and method not in ('GET', 'HEAD') and (
            family == '/backend-api/me' or (family.startswith('/backend-api/settings')
                and family not in ('/backend-api/settings/user', '/backend-api/settings/account_user_setting'))))
    )
    if blocked:
        return JSONResponse({'detail': '请返回 Dashboard 管理套餐、账户设置和帮助。'},
                            status_code=403, headers={'Cache-Control': 'no-store'})
    return None


async def enforce_account_settings(request, path):
    """Retain the established harmless theme protocol, reject account changes."""
    family = '/' + path.strip('/').replace('backend-alt/', 'backend-api/', 1)
    if request.method in ('GET', 'HEAD') or family not in (
            '/backend-api/settings/user', '/backend-api/settings/account_user_setting'):
        return
    if is_exclusive():
        return
    pairs = list(request.query_params.multi_items())
    body = await request.body()
    if body:
        try:
            fields = json.loads(body, object_pairs_hook=lambda items: items)
            if not isinstance(fields, list) or any(not isinstance(item, tuple) for item in fields):
                raise ValueError('Invalid setting')
            pairs.extend(fields)
        except (ValueError, UnicodeDecodeError):
            raise HTTPException(403, 'Account settings are managed by the service') from None
    values = dict(pairs)
    theme = values.get('theme') if family.endswith('/user') else values.get('value')
    keys = {'theme'} if family.endswith('/user') else {'feature', 'value'}
    if (len(pairs) != len(keys) or set(values) != keys
            or theme not in ('dark', 'light', 'system')
            or (family.endswith('/account_user_setting') and values.get('feature') != 'theme')):
        raise HTTPException(403, 'Account settings are managed by the service')


def enforce_personal_conversation(body):
    """The shared composer cannot invoke a hidden project or GPT by its ID."""
    if (body.get('gizmo_id') or body.get('project_id')) and not is_exclusive():
        raise HTTPException(403, 'Projects and GPTs are unavailable on shared seats')
