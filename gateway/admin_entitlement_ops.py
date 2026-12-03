"""Explicit entitlement operations. The application owns router registration."""
import asyncio
import hashlib
import sqlite3

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from app import templates
from gateway import admin, admin_config
from utils import admin_entitlement_ops as operations
from utils import store, user_csrf


router = APIRouter()


async def _call(func, *args):
    try:
        return await asyncio.to_thread(func, *args)
    except operations.OperationError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    except (sqlite3.Error, store.StoreError):
        raise HTTPException(503, '操作记录暂时不可用，请保留操作 ID 后重试核实') from None


async def page(request: Request):
    redirect = admin_config._page_gate(request)
    if redirect is not None:
        return redirect
    prefix = '/' + admin.api_prefix if admin.api_prefix else ''
    return templates.TemplateResponse('admin_entitlement_ops.html', {
        'request': request, 'api_prefix': admin.api_prefix, 'nav_active': 'entitlement-ops',
        'ops_root': prefix + '/admin/api/entitlement-ops',
    }, headers={'Cache-Control': 'no-store'})


async def lookup(request: Request, query: str = ''):
    admin.require_admin_auth(request)
    return JSONResponse(await _call(operations.lookup, query), headers={'Cache-Control': 'no-store'})


async def operation(request: Request, operation_id: str = ''):
    admin.require_admin_auth(request)
    result = await _call(operations.get_operation, operation_id)
    if result is None:
        raise HTTPException(404, '没有找到该操作')
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})


async def mutate(request: Request):
    admin.require_admin_auth(request)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, '请提交有效的 JSON') from None
    if not isinstance(body, dict):
        raise HTTPException(400, '请提交有效的操作对象')
    user_csrf.verify(request, body.get('csrf_token'))
    stage = request.url.path.rsplit('/', 1)[-1]
    if stage == 'preview':
        result = await _call(operations.preview, body)
    elif stage == 'reconcile':
        result = await _call(operations.reconcile, body.get('operation_id'))
    else:
        actor = 'admin:' + hashlib.sha256(admin.get_current_admin_token(request).encode()).hexdigest()[:16]
        result = await _call(operations.commit, body, actor)
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})


for prefix in ('', '/' + admin.api_prefix) if admin.api_prefix else ('',):
    router.add_api_route(prefix + '/admin/entitlement-ops', page, methods=['GET'])
    router.add_api_route(prefix + '/admin/api/entitlement-ops/lookup', lookup, methods=['GET'])
    router.add_api_route(prefix + '/admin/api/entitlement-ops/operation', operation, methods=['GET'])
    for stage in ('preview', 'commit', 'reconcile'):
        router.add_api_route(prefix + '/admin/api/entitlement-ops/' + stage, mutate, methods=['POST'])
