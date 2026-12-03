"""Owner-scoped quota reads. Browser requests never choose upstream credentials."""
import sqlite3
from contextlib import closing

from fastapi import APIRouter,HTTPException,Request
from fastapi.responses import JSONResponse
from gateway.user import _current_email
from gateway.chat_access import current
from utils import store,user_csrf,ratelimit,feature_quota_service as service

router=APIRouter()


def owned_entitlement(email,eid):
    user=store.get_user_auth(email,strict=True)
    with closing(store._connect()) as c:
        row=c.execute('SELECT s.account_id FROM user_entitlements e JOIN entitlement_seats s '
                      'ON s.entitlement_id=e.entitlement_id WHERE e.user_id=? AND e.entitlement_id=? '
                      'AND s.released=0',(user['user_id'],eid)).fetchone()
    if not row:raise HTTPException(404,'未找到当前套餐席位')
    return user['user_id'],row[0]


@router.get('/api/feature-quotas/{eid}')
async def quota_read(request:Request,eid:str):
    uid,_=owned_entitlement(_current_email(request),eid)
    return JSONResponse(service.entitlement_view(uid,eid),headers={'Cache-Control':'no-store'})


@router.post('/api/feature-quotas/{eid}/sync')
async def quota_sync(request:Request,eid:str):
    email=_current_email(request)
    user_csrf.verify(request,request.headers.get('x-csrf-token'))
    uid,account=owned_entitlement(email,eid)
    if not ratelimit.allow('quota:'+uid,10):raise HTTPException(429,'同步较频繁，请稍后重试')
    try:
        await service.sync(account)
        service.allocate_formal(account)
    except (ValueError,TimeoutError,sqlite3.Error,store.StoreError):
        raise HTTPException(503,'额度暂时无法同步，普通聊天仍可使用') from None
    return JSONResponse(service.entitlement_view(uid,eid),headers={'Cache-Control':'no-store'})


@router.get('/backend-api/chatshare/feature-quotas')
async def mirror_quota_read():
    context=current()
    if context is None:raise HTTPException(401,'Chat session required')
    if context.is_trial or context.is_test or context.is_promotion or context.is_free or context.is_welfare_continuation:
        # A shared upstream balance is not a personal promise for elastic mounts.
        return JSONResponse({'status':'shared_pool','available':None},headers={'Cache-Control':'no-store'})
    return JSONResponse(service.entitlement_view(context.user_id,context.entitlement_id),
                        headers={'Cache-Control':'no-store'})
