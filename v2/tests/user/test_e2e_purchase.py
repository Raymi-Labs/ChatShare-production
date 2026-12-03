"""整条购买链路端到端（用假渠道）。

这一组测试回答的是用户那句「我希望你在前面测试的时候都用 Mock，保证整个链路
都测试通」——**从注册到能坐在车里说话**，一次走完：

    注册 → 验证邮箱 → 拿到体验次数 → 下单 → （假）渠道回调 → 权益与席位
         → 拿到进入票据 → 聊天域建立会话 → 发出第一条消息

它不是单元测试的重复。单元测试各自证明自己那段对，这里证明**它们接得上**：
下单占了座、回调把权益开出来了、席位真的指向一个能用的号、进入票据认得出
这个席位、聊天域认得出这张票据。

渠道那一侧用假回调体：签名按 `payments.sign` 现算，所以**验签这道门是真在跑的**，
不是被绕过。真钱那一笔由用户自己走。
"""
import asyncio
import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from chatshare import clock, config
from chatshare.commerce import offers, orders, payments
from chatshare.mirror import entry, research
from chatshare.pool import accounts
from chatshare.site import app as site_app
from chatshare.site import routes_chat
from chatshare.upstream.client import Upstream


def run(coro):
    return asyncio.run(coro)


class FakeUpstream:
    """假上游。只回应用到的两类请求。"""

    def __init__(self):
        self.calls: list[dict] = []

    async def __call__(self, lease, method, url, *, headers=None, json_body=None,
                       stream=False, timeout=None):
        self.calls.append({"method": method, "url": url, "json": json_body})
        if url.endswith("/backend-api/conversation/init"):
            return Upstream(status=200, headers={"content-type": "application/json"},
                            body=json.dumps({
                                "limits_progress": [
                                    {"feature_name": "deep_research", "remaining": 25,
                                     "reset_after": None},
                                ],
                            }).encode())
        return Upstream(status=200, headers={"content-type": "application/json"},
                        body=b'{"ok":true}')


@pytest.fixture
def upstream(monkeypatch):
    fake = FakeUpstream()
    monkeypatch.setattr("chatshare.mirror.proxy.client.request", fake)
    return fake


@pytest.fixture
def epay(monkeypatch):
    """配上假的易支付参数。密钥是假的，但签名与验签走的是真代码。"""
    from dataclasses import replace
    # `epay_url` 是**基地址**，`begin_url` 自己会拼 `/submit.php`。
    settings = replace(config.settings,
                       epay_url="https://pay.example",
                       epay_pid="1001", epay_key="test-key-not-real",
                       pay_channel="alipay")
    monkeypatch.setattr(config, "settings", settings)
    return settings


@pytest.fixture
def car(db, seed):
    """一个能坐人的号，带凭据。"""
    account_id = seed("a_car0000000000000001")
    run(accounts.put_credential(db, account_id, "sess", "upstream-session"))
    return account_id


def _outbox(monkeypatch) -> list:
    """拦下发信。"""
    box: list[tuple[str, str]] = []

    async def fake_verify(to, link):
        box.append((to, link))

    monkeypatch.setattr("chatshare.site.auth.mailer.send_verify", fake_verify)
    monkeypatch.setattr("chatshare.site.auth.mailer.send_reset", fake_verify)
    return box


async def _signed_callback(db, order_id: str, amount_minor: int) -> dict:
    """按渠道协议拼一个回调体（含真签名）。"""
    order = await orders.get(db, order_id)
    payload = {
        "pid": config.settings.epay_pid,
        "trade_no": "20260930000001",
        "out_trade_no": order_id,
        "type": "alipay",
        "name": str(order["offer_id"]),
        "money": payments.minor_to_money(amount_minor),
        "trade_status": "TRADE_SUCCESS",
    }
    payload["sign"] = payments.sign(payload, config.settings.epay_key)
    payload["sign_type"] = "MD5"
    return payload


def test_整条链路从注册到坐进车里说话(db, car, epay, upstream, monkeypatch):
    box = _outbox(monkeypatch)
    offer_id = offers.make_offer_id("plus", 3, 30)
    run(offers.sync(db))

    async def flow():
        application = site_app.create_app(db=db)
        transport = httpx.ASGITransport(app=application)
        async with application.router.lifespan_context(application):
            async with httpx.AsyncClient(transport=transport, follow_redirects=False,
                                         base_url=config.settings.site_origin) as c:

                # ---- 1. 注册 ----
                r = await c.post("/register", data={"email": "buyer@example.com", "password": "a good passphrase"})
                assert r.status_code in (200, 303), r.text
                assert box, f"注册要发验证信：status={r.status_code} body={r.text[:400]}"

                # ---- 2. 验证邮箱 → 自动到账 10 次体验 ----
                token = box[0][1].split("token=", 1)[1]
                r = await c.get(f"/verify?token={token}")
                assert r.status_code in (200, 303)

                # ---- 3. 登录 ----
                r = await c.post("/login", data={"email": "buyer@example.com", "password": "a good passphrase"})
                assert r.status_code == 303, r.text
                assert "cs_sid" in c.cookies

                # ---- 4. 下单：跳收银台，而且真的占了座 ----
                r = await c.post("/checkout", data={"offer_id": offer_id})
                assert r.status_code == 303, r.text
                cashier = r.headers["location"]
                assert cashier.startswith(epay.epay_url)
                params = parse_qs(urlsplit(cashier).query)
                order_id = params["out_trade_no"][0]
                expected = payments.minor_to_money(offers.price_of("plus", 3, 30))
                assert params["money"][0] == expected, "金额要来自订单快照"
                assert params["notify_url"][0].endswith("/pay/notify")

                # ---- 5. 假渠道回调（签名是真算的）----
                callback = await _signed_callback(db, order_id, offers.price_of("plus", 3, 30))
                r = await c.post("/pay/notify", data=callback)
                assert r.status_code == 200
                assert r.text.strip() == "success", "渠道只认这个字符串"

                # ---- 6. 权益开出来了，而且坐进了那个号 ----
                paid = await orders.get(db, order_id)
                assert paid["status"] == "paid"
                assert paid["entitlement_id"], "付款要回填到具体那张月票"

            # ---- 7. 进入票据认出这个席位 ----
            with db.read() as conn:
                user_id = conn.execute(
                    "SELECT user_id FROM users WHERE email='buyer@example.com'"
                ).fetchone()["user_id"]
            seat = await entry.resolve_seat(db, user_id)
            assert seat.account_id == car
            assert seat.exclusive is False, "3 人车不是独享"

            ticket, _ = await entry.issue(db, user_id)

            # ---- 8. 聊天域：一次性票据换出登录态 ----
            chat = routes_chat.create_chat_app(db=db)
            chat_transport = httpx.ASGITransport(app=chat)
            async with chat.router.lifespan_context(chat):
                async with httpx.AsyncClient(transport=chat_transport,
                                             follow_redirects=False,
                                             base_url="https://plus.chatshare.tv") as cc:
                    r = await cc.get(f"/enter?t={ticket}")
                    assert r.status_code == 303, r.text
                    assert "cs_sid" in cc.cookies, "票据要换出聊天域的登录态"

                    # 票据只能用一次
                    r = await cc.get(f"/enter?t={ticket}")
                    assert r.status_code == 404

                    # ---- 9. 坐下之后真的能读到一个官方页面 ----
                    r = await cc.get("/")
                    assert r.status_code == 200
                    assert b"data-chatshare-inject" in r.content

                    # ---- 10. 沙箱资源走我们自己的路由 ----
                    # 研究面板跑在 iframe 里，资源来自 web-sandbox.oaiusercontent.com。
                    # 那个域用户连不上，没有这一层研究面板一直白屏。
                    r = await cc.get("/sandbox/bootstrap.js")
                    assert r.status_code == 200, "沙箱资源要能取到"
                    assert r.headers.get("etag"), "要有 ETag，否则每次都回上游"

                    # 沙箱的地址被改写过，指向我们自己——不能留上游的域名，
                    # 否则浏览器会去直连一个用户根本连不上的域。
                    assert b"oaiusercontent.com" not in r.content

                    # ---- 11. 顺手读到的研究额度会进额度视图 ----
                    r = await cc.get("/backend-api/conversation/init")
                    assert r.status_code == 200

            view = await research.quota_view(db, user_id)
            # 25 次按这辆车的 3 个座位切成 9/8/8，他坐第一个座位。
            assert view["remaining"] == 9
            # **这一条才是重点**：份额按车的座位数切，不按「当前坐了几个人」切。
            # 按后者切的话，先上车的一个人会看到整车的 25 次并把它用光，
            # 后面上车的人一分钱没少花却什么都分不到。
            assert view["remaining"] < 25, "一个乘客不能看到整辆车的额度"

    run(flow())


def test_伪造签名的回调不给开通(db, car, epay, monkeypatch):
    """**这是唯一一道「钱真的到了」的门。** 验不过就什么都不做。"""
    _outbox(monkeypatch)
    run(offers.sync(db))

    async def flow():
        application = site_app.create_app(db=db)
        transport = httpx.ASGITransport(app=application)
        async with application.router.lifespan_context(application):
            async with httpx.AsyncClient(transport=transport, follow_redirects=False,
                                         base_url=config.settings.site_origin) as c:
                await c.post("/register", data={"email": "f@example.com", "password": "a good passphrase"})
                await c.post("/login", data={"email": "f@example.com", "password": "a good passphrase"})
                r = await c.post("/checkout", data={"offer_id": offers.make_offer_id("plus", 3, 30)})
                order_id = parse_qs(urlsplit(r.headers["location"]).query)["out_trade_no"][0]

                forged = await _signed_callback(db, order_id, offers.price_of("plus", 3, 30))
                forged["sign"] = "0" * 32
                r = await c.post("/pay/notify", data=forged)
                assert r.status_code == 400
                assert r.text.strip() == "fail"

                order = await orders.get(db, order_id)
                assert order["status"] == "pending", "验签不过绝不能落库"

    run(flow())


def test_改小金额的回调不给开通(db, car, epay, monkeypatch):
    """签名字段本身是合法的，但金额被改过——签名会因此对不上。"""
    _outbox(monkeypatch)
    run(offers.sync(db))

    async def flow():
        application = site_app.create_app(db=db)
        transport = httpx.ASGITransport(app=application)
        async with application.router.lifespan_context(application):
            async with httpx.AsyncClient(transport=transport, follow_redirects=False,
                                         base_url=config.settings.site_origin) as c:
                await c.post("/register", data={"email": "g@example.com", "password": "a good passphrase"})
                await c.post("/login", data={"email": "g@example.com", "password": "a good passphrase"})
                r = await c.post("/checkout", data={"offer_id": offers.make_offer_id("plus", 3, 30)})
                order_id = parse_qs(urlsplit(r.headers["location"]).query)["out_trade_no"][0]

                callback = await _signed_callback(db, order_id, offers.price_of("plus", 3, 30))
                callback["money"] = "0.01"          # 改了金额但不重签
                r = await c.post("/pay/notify", data=callback)
                assert r.status_code == 400

                order = await orders.get(db, order_id)
                assert order["status"] == "pending"

    run(flow())


def test_重复回调不重复开通(db, car, epay, monkeypatch):
    """渠道在没收到 success 之前会重复通知。第二次不能又开一张月票。"""
    _outbox(monkeypatch)
    run(offers.sync(db))

    async def flow():
        application = site_app.create_app(db=db)
        transport = httpx.ASGITransport(app=application)
        async with application.router.lifespan_context(application):
            async with httpx.AsyncClient(transport=transport, follow_redirects=False,
                                         base_url=config.settings.site_origin) as c:
                await c.post("/register", data={"email": "h@example.com", "password": "a good passphrase"})
                await c.post("/login", data={"email": "h@example.com", "password": "a good passphrase"})
                r = await c.post("/checkout", data={"offer_id": offers.make_offer_id("plus", 3, 30)})
                order_id = parse_qs(urlsplit(r.headers["location"]).query)["out_trade_no"][0]

                callback = await _signed_callback(db, order_id, offers.price_of("plus", 3, 30))
                for _ in range(3):
                    r = await c.post("/pay/notify", data=callback)
                    assert r.text.strip() == "success"

                with db.read() as conn:
                    n = conn.execute(
                        "SELECT COUNT(*) FROM entitlements WHERE state='active'"
                    ).fetchone()[0]
                assert n == 1, "三次通知只能开出一张月票"

    run(flow())


def test_从收银台回来不改变订单状态(db, car, epay, monkeypatch):
    """用户可以直接改地址栏。回来就开通等于白送。"""
    _outbox(monkeypatch)
    run(offers.sync(db))

    async def flow():
        application = site_app.create_app(db=db)
        transport = httpx.ASGITransport(app=application)
        async with application.router.lifespan_context(application):
            async with httpx.AsyncClient(transport=transport, follow_redirects=False,
                                         base_url=config.settings.site_origin) as c:
                await c.post("/register", data={"email": "i@example.com", "password": "a good passphrase"})
                await c.post("/login", data={"email": "i@example.com", "password": "a good passphrase"})
                r = await c.post("/checkout", data={"offer_id": offers.make_offer_id("plus", 3, 30)})
                order_id = parse_qs(urlsplit(r.headers["location"]).query)["out_trade_no"][0]

                r = await c.get(f"/pay/return?order_id={order_id}")
                assert r.status_code == 303

                order = await orders.get(db, order_id)
                assert order["status"] == "pending", "回来不等于付过钱"

    run(flow())
