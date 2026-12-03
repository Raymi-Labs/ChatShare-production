"""下单与收款（方案 5.1–5.2）。

**这一条是把钱变成服务的唯一一条路。** 两份谨慎：

  1. **下单即占座。** 订单落库的同一条事务里挑号并占住，售罄就整笔回滚
     （`commerce.orders.create` 里做，这里不重复判断）。不占座的话，
     两个人同时买最后一个位子会都付款成功，然后其中一个没有车坐。
  2. **回调是唯一一道「钱真的到了」的门。** 验签、核商户号、核交易状态，
     任何一条不成立都不许落库。验不过就什么都不做——宁可不发货，
     也不能把没到账的订单标成已付款。

**回调必须能被重复调用。** 易支付在没收到 `success` 之前会重复通知，
网络抖动也会导致重发。重复通知不重复开通（`orders.pay` 里按流水号幂等）。
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import PlainTextResponse, RedirectResponse

from chatshare import clock, config
from chatshare.commerce import offers as offers_mod
from chatshare.commerce import orders, payments
from chatshare.errors import NotFound, PaymentRejected
from chatshare.site import deps

router = APIRouter()

# 易支付认这个字符串。返回别的它就会一直重发。
ACK = "success"


@router.post("/checkout")
async def checkout(db: deps.DbDep, user: deps.UserDep,
                   offer_id: Annotated[str, Form()],
                   method: Annotated[str, Form()] = ""):
    """下单并跳到收银台。

    订单先落库再跳转：跳转本身可能被用户关掉，落了库才有「15 分钟后自动关单」
    这条兜底。**先跳再落库的话，关掉页面的那些订单会永远挂着占位。**
    """
    # `load` 自己只认 listed=1 的商品，下架的在这里就抛 NotFound。
    await offers_mod.load(db, offer_id)

    order_id = await orders.create(db, user_id=user.user_id, offer_id=offer_id,
                                   now=clock.now())
    return RedirectResponse(
        await _cashier_url(db, order_id, method or config.settings.pay_channel),
        status_code=303)


@router.post("/checkout/upgrade")
async def checkout_upgrade(db: deps.DbDep, user: deps.UserDep,
                           entitlement_id: Annotated[str, Form()],
                           method: Annotated[str, Form()] = ""):
    """补差价换车型。金额是差价，不是独享的全价。"""
    order_id = await orders.create_upgrade(db, user_id=user.user_id,
                                           entitlement_id=entitlement_id,
                                           now=clock.now())
    return RedirectResponse(
        await _cashier_url(db, order_id, method or config.settings.pay_channel),
        status_code=303)


async def _cashier_url(db, order_id: str, method: str) -> str:
    """拼收银台地址。

    金额**从订单里读，不从表单里读**——表单是客户端可控的，
    拿它去拼支付金额等于让用户自己定价。

    两个回调地址都由配置里的本站域名提供。**不能用请求头里的 Host**：
    那是客户端可控的，改一下就能把回调引到别人的服务器上。
    """
    order = await orders.get(db, order_id)
    base = config.settings.site_origin.rstrip("/")
    return payments.begin_url(
        order_id=order_id, offer_id=str(order["offer_id"]),
        amount_minor=int(order["amount_minor"]),
        method=method or config.settings.pay_channel,
        notify_url=f"{base}/pay/notify",
        return_url=f"{base}/pay/return",
    )


@router.post("/pay/notify")
async def pay_notify(db: deps.DbDep, request: Request):
    """渠道回调。**这是唯一一道「钱真的到了」的门。**

    返回体必须是纯文本 `success`，否则渠道会一直重发。
    """
    form = dict(await request.form())
    try:
        callback = payments.verify(form)
        settlement = await orders.pay(db, callback, now=clock.now())
    except PaymentRejected:
        # 验签不过：什么都不做。给渠道一个明确的失败，不要吞掉——
        # 吞掉会让「有人伪造回调」这件事在日志里看不见。
        return PlainTextResponse("fail", status_code=400)
    except Exception:                                 # noqa: BLE001
        # 内部错误（比如数据库暂时锁住）：回 fail 让渠道重发。
        # **不能回 success**——那是告诉渠道「货已发出」。
        return PlainTextResponse("fail", status_code=500)

    # 迟到付款、关单后又没有空位这几种情况，`orders.pay_on` 已经在同一条事务里
    # 把这些订单转成人工待办了，钱不会丢。这里一律回 success：渠道重发也解决不了，
    # 只会把同一个问题刷满日志。**要人看的那一条在待办队列里，不在回调重试里。**
    return PlainTextResponse(ACK)


@router.get("/pay/return")
async def pay_return(user: deps.UserDep, order_id: str = ""):
    """用户从收银台回来。**只负责跳转，不改变任何状态。**

    订单状态一律以回调为准：用户是可以直接改地址栏的，
    如果他回来我们就把订单标成已付款，那等于白送。
    """
    target = f"/orders?focus={order_id}" if order_id else "/orders"
    return RedirectResponse(target, status_code=303)
