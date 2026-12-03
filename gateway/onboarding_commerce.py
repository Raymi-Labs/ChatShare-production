"""Owner order lookup/export and authenticated first-event operator counts."""
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from gateway import admin
from gateway.user import _current_email
from utils import audit, onboarding_commerce as commerce, store

router = APIRouter()


def order_records(request, *, email):
    try:
        return commerce.orders(email=email, filters=commerce.OrderFilters.from_query(request.query_params))
    except ValueError:
        raise HTTPException(400, '订单筛选条件无效') from None
    except store.StoreError:
        raise HTTPException(503, '订单暂时无法读取，请稍后重试') from None


def download(rows):
    return Response(commerce.order_csv(rows), media_type='text/csv',
                    headers={'Content-Disposition': 'attachment; filename="chatshare-orders.csv"',
                             'Cache-Control': 'no-store'})


async def orders_api(request: Request):
    rows = order_records(request, email=_current_email(request))
    return {'records': commerce.public_orders(rows), 'summary': {'total': len(rows)}}


async def orders_export(request: Request):
    return download(order_records(request, email=_current_email(request)))


async def admin_orders_export(request: Request):
    admin.require_admin_auth(request)
    email = request.query_params.get('email') or None
    if email is not None and len(email) > 320:
        raise HTTPException(400, '用户邮箱过长')
    rows = order_records(request, email=email)
    if not audit.record('orders.export', actor='admin', detail={'count': len(rows), 'source': 'admin'}):
        raise HTTPException(503, '导出审计暂时无法保存，请稍后重试')
    return download(rows)


async def funnel_api(request: Request):
    admin.require_admin_auth(request)
    try:
        window = commerce.OrderFilters.from_query(request.query_params)
        until = window.until if window.until is not None else int(time.time()) + 1
        since = window.since if window.since is not None else max(0, until - 30 * 86400)
        return commerce.funnel(since=since, until=until)
    except ValueError:
        raise HTTPException(400, '时间范围无效，请检查开始和结束时间') from None
    except store.StoreError:
        raise HTTPException(503, '首次体验统计暂时无法读取，请稍后重试') from None


for prefix in ('', '/' + admin.api_prefix) if admin.api_prefix else ('',):
    router.add_api_route(prefix + '/api/orders', orders_api, methods=['GET'])
    router.add_api_route(prefix + '/wallet/export.csv', orders_export, methods=['GET'])
    router.add_api_route(prefix + '/admin/api/orders/export.csv', admin_orders_export, methods=['GET'])
    router.add_api_route(prefix + '/admin/api/funnel', funnel_api, methods=['GET'])
