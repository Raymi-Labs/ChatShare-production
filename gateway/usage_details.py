"""Authenticated detail pages and exports share one owner-scoped query."""
from datetime import datetime
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from gateway.user import _current_email, _render_with_csrf, page_auth
from utils import store, usage_details as details

router = APIRouter()
KIND_LABELS = {'chat': '对话', 'research': '深度研究', 'image': '生图', 'voice': '语音',
               'search': '网页搜索', 'unknown': '类型未知'}
OUTCOME_LABELS = {'processing': '处理中', 'success': '成功', 'failed': '失败', 'cancelled': '已取消'}


def filters_for(request, *, admin=False):
    q = request.query_params
    def stamp(key, default):
        value = q.get(key, '')
        if not value:
            return default
        if len(value) == 10 and value[4] == '-' and value[7] == '-':
            return int(datetime.strptime(value, '%Y-%m-%d').timestamp())
        return int(value)
    try:
        return details.Filters(generation_kind=q.get('generation_kind', ''), outcome=q.get('outcome', ''),
            since=stamp('since', 0), until=stamp('until', None), request_id=q.get('request_id', ''),
            limit=int(q.get('limit') or 500), email=q.get('email', '') if admin else '')
    except (ValueError, OverflowError):
        raise HTTPException(400, '筛选条件无效，请检查时间范围、类型和记录条数') from None


def read(email, filters):
    try:
        return details.query(email=email, filters=filters)
    except store.StoreError:
        raise HTTPException(503, '暂时无法读取使用记录，请稍后重试') from None


def page_context(request, value, *, admin=False):
    keys = ('generation_kind', 'outcome', 'since', 'until', 'request_id', 'limit') + (('email',) if admin else ())
    query = {key: request.query_params.get(key, '') for key in keys}
    return {**value, 'filters': query, 'export_query': urlencode({k: v for k, v in query.items() if v}),
            'kind_labels': KIND_LABELS, 'outcome_labels': OUTCOME_LABELS,
            'filter_date': lambda value: (datetime.fromtimestamp(int(value)).strftime('%Y-%m-%d') if value and value.isdigit() else value),
            'display_time': lambda stamp: datetime.fromtimestamp(stamp).strftime('%Y-%m-%d %H:%M:%S'),
            'nav_active': 'usage', 'load_failed': False}


def download(value, *, admin=False):
    return Response(details.csv_text(value['records'], admin=admin), media_type='text/csv',
                    headers={'Content-Disposition': 'attachment; filename="chatshare-usage.csv"',
                             'Cache-Control': 'no-store'})


@router.get('/api/usage')
async def usage_api(request: Request):
    return read(_current_email(request), filters_for(request))


@router.get('/usage/export.csv')
async def usage_export(request: Request):
    return download(read(_current_email(request), filters_for(request)))


@router.get('/usage')
async def usage_page(request: Request):
    email, redirect = page_auth(request)
    if redirect:
        return redirect
    filters = filters_for(request)
    try:
        value = read(email, filters)
    except HTTPException as exc:
        if exc.status_code != 503:
            raise
        return _render_with_csrf(request, 'usage.html', {'email': email, 'load_failed': True,
                                  'nav_active': 'usage'}, status_code=503)
    return _render_with_csrf(request, 'usage.html', {'email': email, **page_context(request, value)})
