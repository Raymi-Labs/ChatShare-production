"""POST-only queue capabilities: mail scanners cannot consume a reserved seat."""
from fastapi import Depends, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from . import clock
from . import public_queue as queue
from .errors import Denied


class Join(BaseModel):
    email: str = Field(max_length=254)
    tier: str = Field(max_length=4)


class Token(BaseModel):
    token: str = Field(max_length=100)


def install(app,db,templates,origin,mirror_origin,key,same_origin,identity,enabled):
    @app.get('/queue')
    async def page():
        return HTMLResponse(templates.get_template('public_queue.html').render())

    @app.post('/queue/join',dependencies=[Depends(same_origin)])
    async def join(request: Request, body: Join):
        if not enabled:
            raise Denied('邮件预约暂未开放，请稍后再试。')
        # Use the ASGI peer, never an untrusted X-Forwarded-For header.
        source=request.client.host if request.client else 'unknown'
        await db.run(lambda c:queue.request_on(c,body.email,body.tier,source,key,clock.now()))
        return {'message':'预约请求已收到。首次预约请查收确认邮件（也检查垃圾邮件）；正常预约不会重复发送；投递连续失败后，再次提交可申请重试（每天限额）。'}

    @app.post('/queue/confirm',dependencies=[Depends(same_origin)])
    async def confirm(body: Token):
        if not enabled:
            raise Denied('现已改为自选账号，不再排队，请返回首页选择账号。')
        id=queue.verify(key,body.token,'confirm')
        tier=await db.run(lambda c:queue.confirm_on(c,id,clock.now()))
        return {'message':f'已加入 {tier.title()} 预约队列。有空位时将发邮件，为你保留10分钟。预约7天有效。',
                'cancel':queue.capability(key,id,'cancel')}

    @app.post('/queue/cancel',dependencies=[Depends(same_origin)])
    async def cancel(body: Token):
        id=queue.verify(key,body.token,'cancel')
        await db.run(lambda c:queue.cancel_on(c,id,clock.now()))
        return {'message':'预约已取消，不会再发送新的预约通知。正在投递的邮件可能仍会到达。'}

    @app.post('/queue/claim',dependencies=[Depends(same_origin)])
    async def claim(request: Request,body: Token):
        if not enabled:
            raise Denied('现已改为自选账号，不再保留排队席位，请返回首页。')
        id=queue.verify(key,body.token,'claim')
        visitor=await identity(request)
        if not visitor: raise Denied('请启用 Cookie 后重试。')
        ticket=await db.run(lambda c:queue.claim_on(c,id,visitor,clock.now()))
        return {'redirect':f'{mirror_origin}/enter?t={ticket}'}
