"""Announcement editing, publication and authenticated per-item reading."""
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse, JSONResponse

from app import templates
from gateway import admin
from gateway.user import _render_with_csrf, page_auth, _current_email
from utils import communications as content, store, user_csrf

router = APIRouter()
ADMIN_PATH = '/admin/communications'


def _root():
    return ('/' + admin.api_prefix if admin.api_prefix else '') + ADMIN_PATH


def _run(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except LookupError:
        raise HTTPException(404, '公告不存在或已撤下') from None
    except store.StoreError:
        raise HTTPException(503, '保存或读取失败，请稍后重试') from None


def _render(request, **context):
    from utils import community
    context['community_stats'] = _run(community.summary)
    return templates.TemplateResponse('admin_communications.html', {
        'request': request, 'api_prefix': admin.api_prefix, 'nav_active': 'communications',
        'communications_root': _root(), **context})


async def admin_page(request: Request, announcement_id: str = ''):
    admin.require_ip_whitelist(request)
    if not admin.is_admin_authorized(request):
        return RedirectResponse(admin.admin_login_path(), status_code=303)
    admin.require_admin_auth(request)
    selected = _run(content.get, announcement_id, published_only=False) if announcement_id else None
    if announcement_id and not selected:
        raise HTTPException(404, '公告不存在')
    return _render(request, announcements=_run(content.list_announcements, admin=True),
                   selected=selected or {}, preview=None)


async def write(request: Request):
    admin.require_admin_auth(request)
    form = await request.form()
    user_csrf.verify(request, form.get('csrf_token'))
    action = request.url.path.rsplit('/', 1)[-1]
    eid = str(form.get('announcement_id') or '')
    if action in ('save', 'preview'):
        fields = _run(content.draft, form.get('title'), form.get('body'), False)
        if action == 'preview':
            return _render(request, announcements=_run(content.list_announcements, admin=True),
                           selected={**fields, 'announcement_id': eid}, preview=fields)
        eid = _run(content.save, **fields, announcement_id=eid)
    elif action in ('publish', 'withdraw'):
        _run(content.set_published, eid, action == 'publish')
    elif action == 'support':
        _run(content.save_support, *(form.get(key) for key in ('contact_label', 'contact_value', 'contact_url')))
    return RedirectResponse(_root() + ('?announcement_id=' + eid if eid else ''), status_code=303)


@router.get('/announcements')
async def announcements_page(request: Request):
    email, redirect = page_auth(request)
    if redirect:
        return redirect
    return _render_with_csrf(request, 'announcements.html', {
        'email': email, 'nav_active': 'announcements', 'announcements': _run(content.list_announcements, email, limit=200),
    })


@router.get('/api/user/announcements/unread')
async def unread_announcements(request: Request):
    email = _current_email(request)
    return JSONResponse({'unread': _run(content.has_unread, email)}, headers={'Cache-Control': 'no-store'})


@router.post('/api/user/announcements/seen')
async def seen_announcements(request: Request):
    email = _current_email(request)
    form = await request.form()
    user_csrf.verify(request, form.get('csrf_token'))
    _run(content.mark_seen, form.getlist('announcement_id'), email)
    return JSONResponse({'unread': _run(content.has_unread, email)}, headers={'Cache-Control': 'no-store'})


@router.get('/announcements/{announcement_id}')
async def announcement_page(request: Request, announcement_id: str):
    email, redirect = page_auth(request)
    if redirect:
        return redirect
    item = _run(content.get, announcement_id, email=email)
    if not item:
        raise HTTPException(404, '公告不存在或已撤下')
    return _render_with_csrf(request, 'announcement.html', {'email': email, 'announcement': item,
                                                           'nav_active': 'announcements'})


@router.post('/announcements/{announcement_id}/read')
async def read_announcement(request: Request, announcement_id: str):
    email, redirect = page_auth(request)
    if redirect:
        return redirect
    form = await request.form()
    user_csrf.verify(request, form.get('csrf_token'))
    _run(content.mark_read, announcement_id, email)
    return RedirectResponse('/announcements/' + announcement_id, status_code=303)


for prefix in ('', '/' + admin.api_prefix) if admin.api_prefix else ('',):
    router.add_api_route(prefix + ADMIN_PATH, admin_page, methods=['GET'])
    for action in ('save', 'preview', 'publish', 'withdraw', 'support'):
        router.add_api_route(prefix + ADMIN_PATH + '/' + action, write, methods=['POST'])
