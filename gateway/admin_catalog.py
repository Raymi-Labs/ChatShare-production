"""Persistent sales offers: operator form, validation and explicit confirmation."""
import sqlite3
from urllib.parse import urlencode

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import app, templates
from gateway import admin, admin_config
from utils import catalog_store, plans, store, user_csrf


def _root():
    return f'/{admin.api_prefix}/admin/catalog' if admin.api_prefix else '/admin/catalog'


async def catalog_page(request: Request, plan_id: str = '', saved: str = ''):
    redirect = admin_config._page_gate(request)
    if redirect is not None:
        return redirect
    try:
        rows = [plans.plan_detail(row['id']) for row in catalog_store.all_rows()]
    except (sqlite3.Error, store.StoreError):
        raise HTTPException(503, '套餐目录暂时无法读取，请稍后重试') from None
    selected = next((row for row in rows if row['id'] == plan_id), None)
    return templates.TemplateResponse('admin_catalog.html', {
        'request': request, 'api_prefix': admin.api_prefix, 'nav_active': 'catalog',
        'catalog_root': _root(), 'offers': rows, 'selected': selected, 'saved': saved == '1',
    }, headers={'Cache-Control': 'no-store'})


async def save_catalog(request: Request):
    admin.require_admin_auth(request)
    form = await request.form()
    user_csrf.verify(request, form.get('csrf_token'))
    if form.get('confirm') != '1':
        raise HTTPException(400, '请确认套餐修改后再保存')
    try:
        listed = form.get('listed')
        if listed not in ('true', 'false'):
            raise ValueError
        row = plans.save_plan(
            str(form.get('plan_id') or ''), tier=str(form.get('tier') or ''),
            density=str(form.get('density') or ''), seat_count=int(form.get('seat_count') or ''),
            duration_days=int(form.get('duration_days') or ''), amount_minor=int(form.get('amount_minor') or ''),
            currency=str(form.get('currency') or ''), listed=listed == 'true')
    except (ValueError, TypeError):
        raise HTTPException(400, '套餐未保存：请检查人数、周期、人民币价格及上架状态。同档同人数的长周期日均价格须更低。') from None
    except (sqlite3.Error, store.StoreError):
        raise HTTPException(503, '套餐未能保存，请稍后重试') from None
    return RedirectResponse(_root() + '?' + urlencode({'plan_id': row['id'], 'saved': '1'}), status_code=303)


for prefix in ('', '/' + admin.api_prefix) if admin.api_prefix else ('',):
    app.add_api_route(prefix + '/admin/catalog', catalog_page, methods=['GET'], response_class=HTMLResponse)
    app.add_api_route(prefix + '/admin/catalog/save', save_catalog, methods=['POST'])
