"""Administrator usage lookup and audited exports; no account credentials."""
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from app import templates
from gateway import admin
from gateway.usage_details import download, filters_for, page_context, read
from utils import audit

router = APIRouter()


def root():
    return ('/' + admin.api_prefix if admin.api_prefix else '') + '/admin'


async def usage_api(request: Request):
    admin.require_admin_auth(request)
    return read(None, filters_for(request, admin=True))


async def usage_export(request: Request):
    admin.require_admin_auth(request)
    value = read(None, filters_for(request, admin=True))
    if not audit.record('usage.export', actor='admin', detail={'count': len(value['records']), 'source': 'admin'}):
        raise HTTPException(503, '导出审计暂时无法保存，请稍后重试')
    return download(value, admin=True)


async def usage_page(request: Request):
    admin.require_ip_whitelist(request)
    if not admin.is_admin_authorized(request):
        return RedirectResponse(admin.admin_login_path(), status_code=303)
    admin.require_admin_auth(request)
    filters = filters_for(request, admin=True)
    try:
        value = read(None, filters)
    except HTTPException as exc:
        if exc.status_code != 503:
            raise
        return templates.TemplateResponse('admin_usage.html', {'request': request, 'api_prefix': admin.api_prefix,
            'nav_active': 'usage', 'usage_root': root(), 'load_failed': True}, status_code=503)
    return templates.TemplateResponse('admin_usage.html', {'request': request, 'api_prefix': admin.api_prefix,
        'usage_root': root(), **page_context(request, value, admin=True)})


for prefix in ('', '/' + admin.api_prefix) if admin.api_prefix else ('',):
    router.add_api_route(prefix + '/admin/usage', usage_page, methods=['GET'])
    router.add_api_route(prefix + '/admin/api/usage', usage_api, methods=['GET'])
    router.add_api_route(prefix + '/admin/api/usage/export.csv', usage_export, methods=['GET'])
