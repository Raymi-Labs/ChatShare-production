"""Authenticated reminder claims; GET pages and speculative fetches never consume reminders."""
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from gateway.user import _current_email, _session_payload
from utils import community, configs, store, user_csrf

router = APIRouter()


@router.post('/api/user/community')
async def community_event(request: Request):
    email = _current_email(request)
    form = await request.form()
    user_csrf.verify(request, form.get('csrf_token'))
    payload = _session_payload(request.cookies.get(configs.user_session_cookie, '')) or {}
    sid = payload.get('sid')
    if not sid:
        raise HTTPException(401, '请重新登录')
    try:
        data = community.record(email, sid, form.get('event'))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except store.StoreError:
        raise HTTPException(503, '提醒偏好暂未保存，请稍后重试') from None
    return JSONResponse(data, headers={'Cache-Control': 'no-store'})
