"""商品、下单、付款、进入聊天。

## mock 支付是什么、不是什么

**是**：一个「我已经付了」的按钮，它调的是和真实回调完全相同的那个函数
（`orders.pay_on`）。状态机、幂等、开权益、绑席位、到期重算——全部是真的。

**不是**：一个跳过业务逻辑的后门。接支付宝时换掉的只有「谁来调 `pay_on`、
以及怎么验签」，`pay_on` 本身一行不改。

它**必须在真机上关掉**。一个能自己点「我已付款」的按钮，在没接渠道之前是
必要的，在接了之后是一把后门——所以它跟着 `epay.ready()` 走
（`config.allow_mock_pay`），而不是跟着一个容易忘了改的开关走。

## 回调是唯一一道「钱真的到了」的门

浏览器跳转（`/pay/epay/return`）**绝不结算**：它是可以被伪造的，而这里放的是
真钱。结算只发生在渠道服务器直接打到我们这里的那条通知上，而且要先验签、
核商户号、核交易状态、核金额。

拒掉不等于没收到钱。所以**每一次拒绝都进 `ops_queue`**：金额对不上、
流水号被重复使用、关单之后钱才到——这三件事都可能意味着「用户的钱出去了，
但我们没给他东西」，而那需要人去看，不是写一行日志就完事。

## 进聊天：票据在服务端发，席位在服务端定

`POST /chat/enter` 发一张 60 秒的票据，然后 303 到镜像。
整条链路上客户端唯一拿到的东西是票据字符串，它**不知道自己是几号席位**，
也没有任何办法声明一个。

用 POST 而不是 GET：发票据是一个有副作用的动作（它消耗配额、写一行库），
而 GET 会被浏览器预取、被 Referer 带走、被收藏夹保存下来。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse, Response

from . import (
    allocate,
    clock,
    entry,
    epay,
    free,
    limits,
    offers,
    ops,
    orders,
    seats,
    upgrade,
    users,
    web,
)
from . import entitlements as ents
from .config import settings
from .errors import Conflict, NotFound, PaymentRejected, SoldOut
from .ids import token as new_txn
from .render import render

log = logging.getLogger("carpool")
router = APIRouter()

# 渠道要的是**纯文本** `success`，别的写法它当成没收到，会一直重投。
_ACCEPTED = PlainTextResponse("success")
# 拒绝：非 2xx + `fail`。返回 2xx 就等于告诉渠道「收到了，别重投了」——
# 而我们恰恰希望它重投（比如这笔单暂时没有空位可兑现）。
_REFUSED = PlainTextResponse("fail", status_code=400)

# 订单号允许出现在跳转目标里，所以它的形状要卡住：随机串、路径分隔符、
# 协议相对地址（`//evil.com`）一律不接受。
_ORDER_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _title_of(order) -> str:
    """收银台上显示的商品名。

    用户会在支付宝的账单里看到这一行字，而**账单是他以后用来认出这笔付款的
    唯一东西**。「ChatShare Plus 5 人拼车 30 天」比订单号有用得多。
    升级单要说清是「升级」，因为在账单上看到「独享」而自己买的是 5 人车，
    会让人以为被多收了钱。
    """
    vehicle = "独享" if order.seats == offers.EXCLUSIVE_SEATS else f"{order.seats} 人拼车"
    if order.upgraded_from:
        return f"ChatShare {order.tier.capitalize()} 独享升级（{order.upgraded_from} 人车）"
    return f"ChatShare {order.tier.capitalize()} {vehicle} {order.days} 天"


@dataclass(frozen=True)
class Plan:
    """商品页上的一行：一个档位下的一个车型。

    模板只读这些字段——「还剩几个」「是不是他的」「其他时长有哪些」都在这里
    算完，模板不做判断。判断散进模板之后，「还剩几个」就有了两个定义。
    """

    offer: offers.Offer
    others: list
    left: int
    owned: bool
    # 同档里**还有位子**的其它车型。售罄那一行要指名道姓地把他引过去——
    # 判据里那句是「售罄标『暂时售罄』并列出同档有空位的车型」。让用户自己在
    # 页面上找哪一行还有货，等于把「换个车型」这件事交给运气。
    #
    # 有默认值：这一行**先**建出来、同档的兄弟**后**才算得出来（要等这一档全部
    # 车型都算完才知道谁还有位子）。
    siblings: list = field(default_factory=list)


@router.get("/store")
async def store(request: Request):
    from .app import db, viewer
    who = await viewer(request)

    def work(conn):
        listed = offers.listed_on(conn)
        user = users.get_on(conn, who.user_id) if who else None
        # 已有权益时商品页说的是「续费」而不是「购买」——同一个按钮，
        # 不同的词，因为后果不一样（续费回原座，购买要新座）。
        owned = {(e.tier, e.seats) for e in ents.of_user_on(conn, who.user_id)} \
            if who else set()

        # **用户选的是「档位 → 车型 → 时长」**，所以页面按这个顺序组织：
        # 一个档位一节，一节里每个车型一行，30 天是那一行的主价，
        # 7/90 折在行内（PRD Q47：并排三个价格会让人开始算单价，然后犹豫）。
        #
        # 还剩几个按**车型分别算**：5 人车卖满了不影响独享，而一个全局数字
        # 在多号之后没有意义——「还有 2 个位子」是在哪个号上？
        inventory = allocate.serviceability.inventory_on(conn)
        sections = []
        for tier, title, blurb in offers.TIERS:
            # 先算出来、**再**构造：`Plan` 是 frozen 的，兄弟要在构造时给进去，
            # 而谁还有位子得等同档所有车型都算完才知道。
            raw = []
            for seats in offers.VEHICLE_ORDER:
                mine = [o for o in listed if o.tier == tier and o.seats == seats]
                if not mine:
                    continue
                main = next((o for o in mine if o.days == offers.DEFAULT_DAYS), None)
                if main is None:
                    # 没有默认时长就没有主价可显示。跳过而不是拿 7 天顶上——
                    # 「推荐」那个标签会跟着一起撒谎。
                    continue
                raw.append((main,
                            sorted((o for o in mine if o is not main), key=lambda o: o.days),
                            allocate.seats_left_on(conn, tier, seats, snapshot=inventory),
                            (tier, seats) in owned))
            # 同档的兄弟：给售罄那一行指路。只算**同档**——跨档引过去是在
            # 卖另一个东西（Pro 售罄时把他引到 Plus，价格差一倍）。
            rows = [
                Plan(offer=main, others=others, left=left, owned=owned,
                     siblings=[o[0] for o in raw if o is not item and o[2] > 0])
                for item in raw
                for (main, others, left, owned) in [item]
            ]
            if rows:
                sections.append((title, blurb, rows))
        return user, sections

    user, sections = await db.read(work)
    return render(request, "store.html", user=user, here="store",
                  sections=sections)


@router.post("/order")
async def place_order(request: Request):
    from .app import db, must
    who = await must(request)
    # 下单限流：每一次成功下单都会**占住一个席位**，直到关单或付款。
    # 不限的话，一个人可以把全部位子占满 15 分钟——比抢票更省事的那种占座。
    _, ip = web.client_of(request)
    if not limits.limiter.check("order", f"{ip}:{who.user_id}", clock.now()).ok:
        return web.to("/store", "toofast")
    if not who.verified:
        # 邮箱是订单的归属依据（PRD：邮箱不可改，要改走人工）。
        # 没验证就下单，出问题时我们联系不上他，他也证明不了那笔单是他的。
        return web.to("/dashboard", "needverify")

    form = await request.form()
    offer_id = web.field(form, "offer_id", limit=40)
    at = clock.now()

    try:
        order = await db.run(lambda c: orders.create_on(c, who.user_id, offer_id, at))
    except SoldOut:
        return web.to("/store", "soldout")
    return web.to(f"/pay/{order.order_id}", "ordered")


@router.get("/pay/{order_id}")
async def pay_page(request: Request, order_id: str):
    """付款页：订单摘要在上、支付动作在中、说明在下。

    **付款成功不依赖用户回到这一页**（PRD 要的），所以页面上明说了这一点。
    形态由配置决定：配了真实渠道就是「去支付宝付款」，没配才是 mock 按钮。
    """
    from .app import db, must
    who = await must(request)

    def work(conn):
        order = orders.get_on(conn, order_id)
        return users.get_on(conn, who.user_id), order

    user, order = await db.read(work)
    if order.user_id != who.user_id:
        # 不是你的单，就当它不存在——不说「这是别人的订单」。
        return web.to("/orders")
    if order.status == orders.PAID:
        return web.to("/dashboard", "paid")
    if order.status == orders.CLOSED:
        return web.to("/store", "closed")

    deadline = order.created_at + orders.PENDING_SECONDS
    return render(request, "pay.html", user=user, order=order, deadline=deadline,
                  payable=epay.ready(), method=settings.epay_method,
                  allow_mock=settings.allow_mock_pay)


@router.post("/pay/{order_id}/go")
async def pay_go(request: Request, order_id: str):
    """跳到收银台。

    **签名在这里现拼**，不从页面里带过来：页面可能是几分钟前的（用户开了
    两个标签、或者按了后退），而订单状态在这期间可能已经变了。现拼一次
    顺手把它重新检查一遍。
    """
    from .app import db, must
    who = await must(request)

    def work(conn):
        order = orders.get_on(conn, order_id)
        return order if order.user_id == who.user_id else None

    order = await db.read(work)
    if order is None:
        return web.to("/orders")
    if order.status != orders.PENDING:
        return web.to(f"/orders/{order_id}")

    url = epay.begin_url(
        order_id=order.order_id, title=_title_of(order),
        amount_minor=order.amount_minor,
        notify_url=f"{settings.public_origin}/pay/epay/notify",
        return_url=f"{settings.public_origin}/orders/{order.order_id}",
    )
    log.info("跳转收银台 order=%s", order_id)
    return web.to(url)


@router.get("/pay/epay/return")
async def epay_return(request: Request):
    """用户付完款被渠道跳回本站。**这里绝不结算。**

    浏览器跳转是可以被伪造的：谁都能打开这个地址。真正的事实来自渠道服务器
    发来的那条通知（`/pay/epay/notify`）。所以这里只把人送到订单页，
    并告诉他「如果刚付完，几秒后状态会变」——不是一句「你付好了」。

    订单号只用来拼跳转目标，所以形状先卡住（见 `_ORDER_ID`）：一个能被拼进
    `Location` 的值必须是我们自己能生成的形状，否则就是一个开放跳转。
    """
    from .app import db
    order_id = request.query_params.get("out_trade_no", "")
    known = bool(_ORDER_ID.match(order_id)) and (
        await db.read(lambda c: orders.exists_on(c, order_id)))
    if not known:
        return web.to("/orders")
    return web.to(f"/orders/{order_id}", "payreturn")


async def _payload_of(request: Request) -> dict:
    """回调体。GET 和表单 POST 都收（渠道两种都发）。"""
    if request.method == "POST":
        form = await request.form()
        return dict(form)
    return dict(request.query_params)


async def _refuse(kind: str, fact, detail: str) -> Response:
    """拒掉，并**留下一条要人看的事**。

    见模块文档：拒掉不等于没收到钱。跨进程写一次，因为上面那个事务已经回滚了。
    """
    from .app import db
    await db.run(lambda c: ops.enqueue_on(
        c, kind, fact.order_id,
        f"流水 {fact.provider_txn} 金额 {fact.amount_minor} 分：{detail}"))
    log.warning("易支付回调拒绝 kind=%s order=%s detail=%s",
                kind, fact.order_id, detail)
    return _REFUSED


@router.api_route("/pay/epay/notify", methods=["GET", "POST"])
async def epay_notify(request: Request):
    """渠道的异步通知。**这是唯一一道「钱真的到了」的门。**

    验不过就不落库，而且**不区分原因地对外说同一句话**（`fail`）：具体原因
    进日志和待办表，回给渠道的只有「我不认」。分辨原因地回话等于告诉一个
    能构造回调的人「你猜对了哪一半」。
    """
    from .app import db
    payload = await _payload_of(request)
    try:
        fact = epay.verify(payload)
    except PaymentRejected as exc:
        log.warning("易支付回调验签不过：%s", exc)
        return _REFUSED

    at = clock.now()

    def work(conn):
        order = orders.get_on(conn, fact.order_id)          # 不存在就 NotFound
        if order.amount_minor != fact.amount_minor:
            # **金额不符不能当成付款失败**：钱可能真的收了。
            # `pay_on` 里也有这一道，这里先拦一次是为了让待办里记上订单号。
            raise PaymentRejected(
                f"订单 {order.yuan}，收到 {fact.amount_minor / 100:.2f} 元")
        return orders.pay_on(conn, fact.order_id, fact.provider_txn,
                             fact.amount_minor, at, provider="epay")

    try:
        paid = await db.run(work)
    except NotFound:
        return await _refuse(ops.UNKNOWN_ORDER, fact, "订单号不在库里")
    except PaymentRejected as exc:
        return await _refuse(ops.AMOUNT_MISMATCH, fact, str(exc))
    except Conflict as exc:
        # 同一笔渠道流水被用来激活第二张单：渠道侧对账错乱，或者有人在试。
        return await _refuse(ops.TXN_REPLAY, fact, str(exc))
    except SoldOut as exc:
        # 关单之后钱才到，而这时没有空位可以兑现。**这是用户的钱**，
        # 所以不静默、不自动退款，转人工。
        return await _refuse(ops.LATE_PAYMENT_NO_SEAT, fact, str(exc))

    log.info("易支付回调完成 order=%s 金额分=%s", paid.order_id, fact.amount_minor)
    return _ACCEPTED


@router.post("/pay/{order_id}")
async def pay_mock(request: Request, order_id: str):
    """mock 付款。调的是和真实回调同一个 `orders.pay_on`。

    流水号这里自己造一个。真实回调里它来自渠道，而**它的唯一性是幂等的
    全部依据**（`uniq_orders_txn`），所以 mock 也必须给一个真正唯一的值，
    不能写死成 `"mock"`——写死的话第二笔订单会被唯一索引拦住，
    而那是一个只在第二笔出现的 bug。

    配了真实渠道之后这条路**不存在**（404），不是「返回一个错误页面」：
    一个能自己点「我已付款」的按钮，就是一间没有锁的后门。
    """
    from .app import db, must
    if not settings.allow_mock_pay or settings.epay_ready:
        raise HTTPException(status_code=404, detail="Not Found")
    who = await must(request)
    at = clock.now()

    def work(conn):
        order = orders.get_on(conn, order_id)
        if order.user_id != who.user_id:
            return None
        return orders.pay_on(conn, order_id, f"mock-{new_txn()}",
                             order.amount_minor, at)

    paid = await db.run(work)
    if paid is None:
        return web.to("/orders")
    log.info("mock 付款完成 order=%s", order_id)
    return web.to("/dashboard", "paid")


@router.get("/upgrade/{entitlement_id}")
async def upgrade_page(request: Request, entitlement_id: str):
    """升独享：先给人看要补多少钱、是原地升还是换一个号。"""
    from .app import db, must
    who = await must(request)
    at = clock.now()

    def work(conn):
        try:
            ent = ents.get_on(conn, entitlement_id)
        except KeyError:
            # 认不出的 id 和「不是你的票」走同一个出口：都回概览。
            # 分开处理（404 / 403）等于告诉外面「这个 id 存在」。
            return None
        # 免费票没有升级这回事（差价会按十年剩余天数算），手拼 URL 也一样。
        if ent.user_id != who.user_id or ent.tier == "free":
            return None
        where = seats.seat_on(conn, entitlement_id)
        in_place = where is not None and upgrade.can_upgrade_in_place(conn, where.account_id)
        fee = upgrade.upgrade_fee_minor(conn, ent.tier, ent.seats, ent.ends_at - at)
        return (users.get_on(conn, who.user_id), ent, in_place, fee,
                where is not None)

    found = await db.read(work)
    if found is None:
        return web.to("/dashboard")
    user, ent, in_place, fee, has_seat = found
    return render(request, "upgrade.html", user=user, ent=ent, in_place=in_place,
                  fee=fee, has_seat=has_seat,
                  remaining_days=max(0, (ent.ends_at - at) // clock.DAY))


@router.post("/upgrade/{entitlement_id}")
async def upgrade_place(request: Request, entitlement_id: str):
    """开一张升级单，然后**走和买东西完全一样的那条付款路**。

    升级不是一条特殊的付款路径：它是一张订单，有金额、有效期、渠道流水号，
    支付宝那边看到的是「ChatShare Plus 独享升级」。所以它复用的是 `/pay/{id}`
    那一套（15 分钟关单、幂等、回调校验）。
    """
    from .app import db, must
    who = await must(request)
    at = clock.now()

    def mine(conn) -> bool:
        try:
            ent = ents.get_on(conn, entitlement_id)
        except KeyError:
            return False
        return ent.user_id == who.user_id

    if not await db.read(mine):
        # 认不出的 id 和「不是他的票」回同一个地方。手拼一个 URL 的人
        # 看到的和不存在的 id 一模一样——查不出「有哪些票存在」。
        return web.to("/dashboard")

    try:
        order = await db.run(lambda c: orders.create_upgrade_on(
            c, who.user_id, entitlement_id, at))
    except SoldOut:
        # 车上还有别人，而没有空号可以放独享——这是「暂时」的，不是拒绝。
        return web.to(f"/upgrade/{entitlement_id}", "upsoldout")
    # **`Denied` 不在这里接。** 它带着一句写给用户的话（「这张票已经到期了，
    # 重新买一张独享比补差价更合适」），交给统一的业务拒绝页去渲染，
    # 半路接住只会把那句话换成一句没有信息量的话。
    return web.to(f"/pay/{order.order_id}", "ordered")


@router.post("/free/claim")
async def claim_free(request: Request):
    """领一个免费席位（验证邮箱之后）。"""
    from .app import db, must
    who = await must(request)
    if not who.verified:
        return web.to("/dashboard", "needverify")
    try:
        await db.run(lambda c: free.claim_on(c, who.user_id, clock.now()))
    except free.AlreadyHas as exc:
        del exc
        return web.to("/dashboard", "freehave")
    except SoldOut:
        return web.to("/dashboard", "freesoldout")
    return web.to("/dashboard", "freedone")


@router.post("/chat/enter")
async def enter_chat(request: Request):
    """发一张票据，跳到镜像。

    表单里带着**他点的那张卡**（`entitlement_id`）——多权益的人有三张卡，
    不带的话服务端只能挑一张，另外两张的按钮点了等于没点。
    """
    from .app import db, must
    who = await must(request)
    at = clock.now()
    form = await request.form()
    wanted = web.field(form, "entitlement_id", limit=64)
    # 发票据本身不贵，但**每张票进聊天都是一次完整的上游加载**。
    # 一个人连点几十下，换来的是上游眼里的一串异常请求——那些请求是
    # 挂在共享账号上的，封号的风险由同车其他人一起承担。
    if not limits.limiter.check("enter", who.user_id, at).ok:
        return web.to("/dashboard", "toofast")
    ticket = await db.run(lambda c: entry.issue_on(c, who.user_id, at, wanted, session_ref=who.sid))
    return web.to(f"{settings.mirror_origin}/enter?t={ticket}")
