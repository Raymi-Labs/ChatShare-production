"""用户侧页面的页面级测试。

用 httpx 的 ASGITransport 把请求直接交给应用：不起真实服务器、不碰网络。
时间由 `tests/conftest.py` 钉住，库是临时 SQLite。

三处刻意的做法：

* **请求头带 `Accept: text/html`。** app.py 靠它区分「浏览器在导航」和「前端在
  调接口」。不带的话，未登录访问概览页会拿到 403 而不是跳登录页，测到的就不是
  用户实际看到的东西。
* **lifecycle 不跑。** ASGITransport 不触发 startup，所以库由夹具建好、迁移好
  之后直接放进 `app.state`——夹具做的正是 lifespan 里那两行。
* **整段场景在一次 `asyncio.run` 里跑完**（`@scenario`）。ASGI 客户端不能跨事件
  循环使用，所以每个测试的场景只能包在里面，不能拆成多个 run。
"""
from __future__ import annotations

import asyncio
import contextlib
import functools

import httpx
import pytest

from chatshare import clock
from chatshare.commerce import offers, orders, payments
from chatshare.pool import allocate
from chatshare.site import auth, templates
from chatshare.site.app import create_app

PASSWORD = "correct horse battery"


def scenario(fn):
    """把整段场景包进一次 asyncio.run。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


@contextlib.asynccontextmanager
async def site(db):
    app = create_app(db)
    app.state.db = db
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        # 用 https：生产上 site_origin 是 https，登录 cookie 因此带 Secure，
        # 而浏览器（和 httpx）不会把 Secure cookie 发到 http 上。用 http 测的话，
        # 每个「注册后能不能打开概览」的用例都会拿到一个假的跳登录页。
        base_url="https://testserver",
        headers={"accept": "text/html,application/xhtml+xml"},
    ) as client:
        yield client


@pytest.fixture
def sent(monkeypatch):
    """拦下真实发信。SMTP 在测试环境里没有配置。"""
    outbox: list[tuple[str, str]] = []

    async def fake_verify(to, link):
        outbox.append((to, link))

    async def fake_reset(to, link):
        outbox.append((to, link))

    monkeypatch.setattr(auth.mailer, "send_verify", fake_verify)
    monkeypatch.setattr(auth.mailer, "send_reset", fake_reset)
    return outbox


def _token(link: str) -> str:
    return link.split("token=", 1)[1]


def _balance(db, user_id: str) -> int:
    """余额。直接读库算，不经过页面，这样页面上写错数字也能测出来。"""
    with db.read() as conn:
        return int(conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM credit_entries"
            " WHERE user_id=? AND expires_at>?", (user_id, clock.now())).fetchone()[0])


async def _register(client, email: str = "a@example.com") -> None:
    response = await client.post("/register", data={"email": email, "password": PASSWORD})
    assert response.status_code == 303, response.text


async def _verify(client, sent, index: int = 0) -> None:
    response = await client.get(f"/verify?token={_token(sent[index][1])}")
    assert response.status_code == 303, response.text


async def _buy(db, user_id: str, offer_id: str, txn: str) -> str:
    """走完整的付款开通：下单占位 → 渠道回调 → 开权益 + 绑席位。

    不直接往库里塞一张权益：页面要显示的是真实路径产出的东西（含席位和状态卡），
    自己造的行会把「页面能不能显示健康状态」这类问题盖住。
    """
    now = clock.now()
    order_id = await orders.create(db, user_id=user_id, offer_id=offer_id, now=now)
    order = await orders.get(db, order_id)
    settlement = await orders.pay(
        db,
        payments.Callback(order_id=order_id, provider_txn=txn,
                           amount_minor=int(order["amount_minor"]), paid_at=now,
                           method="alipay", raw_digest="test"),
        now=now)
    assert settlement.fulfilled
    return order_id


def _user_id(db, email: str) -> str:
    with db.read() as conn:
        return str(conn.execute("SELECT user_id FROM users WHERE email=?",
                                (email,)).fetchone()["user_id"])


def _ends_at(db, email: str) -> int:
    with db.read() as conn:
        return int(conn.execute(
            """SELECT e.ends_at FROM entitlements e JOIN users u ON u.user_id = e.user_id
                WHERE u.email=? ORDER BY e.ends_at DESC LIMIT 1""",
            (email,)).fetchone()["ends_at"])


# ---------------------------------------------------------------- 登录门槛


@scenario
async def test_未登录访问概览跳登录页(db):
    async with site(db) as client:
        home = await client.get("/dashboard")
        account = await client.get("/account")

    assert home.status_code == 303
    assert home.headers["location"] == "/login?next=/dashboard"
    assert account.headers["location"] == "/login?next=/account"


@scenario
async def test_匿名能看落地页商店和帮助(db):
    async with site(db) as client:
        for path in ("/", "/store", "/help", "/login", "/register", "/forgot"):
            page = await client.get(path)
            assert page.status_code == 200, path

        landing = await client.get("/")
        assert 'href="/dashboard"' not in landing.text  # 匿名看不到站内导航
        assert "注册，免费体验" in landing.text
        # 社会证明只用真实数据：没有真实用户数时一个数字都不许出现
        for made_up in ("7,234", "7234", "10000 人"):
            assert made_up not in landing.text


# ---------------------------------------------------------------- 注册与登录


@scenario
async def test_注册后能登录(db, sent):
    async with site(db) as client:
        created = await client.post("/register",
                                   data={"email": "New@Example.com", "password": PASSWORD})
        assert created.status_code == 303
        assert created.headers["location"].startswith("/dashboard?registered=1")
        assert "cs_sid" in created.cookies
        assert (await client.get("/dashboard")).status_code == 200

        # 退出之后回到未登录状态
        await client.post("/logout")
        assert (await client.get("/dashboard")).status_code == 303

        back = await client.post("/login",
                                 data={"email": "new@example.com", "password": PASSWORD})
        assert back.status_code == 303
        assert back.headers["location"] == "/dashboard"
        assert (await client.get("/dashboard")).status_code == 200

    assert sent[0][0] == "new@example.com"
    assert "token=" in sent[0][1]


@scenario
async def test_表单报错回显在页面上而不是JSON(db, sent):
    async with site(db) as client:
        short = await client.post("/register",
                                  data={"email": "b@example.com", "password": "short"})
        assert short.status_code == 200
        assert "至少 8 位" in short.text
        assert short.headers["content-type"].startswith("text/html")

        await _register(client, "a@example.com")
        await client.post("/logout")

        wrong = await client.post("/login",
                                  data={"email": "a@example.com", "password": "wrong-password"})
        assert wrong.status_code == 200
        assert "邮箱或密码不正确" in wrong.text
        # 填过的邮箱留在表单里，用户不用重打
        assert 'value="a@example.com"' in wrong.text

        twice = await client.post("/register",
                                  data={"email": "a@example.com", "password": PASSWORD})
        assert "已经注册过" in twice.text


@scenario
async def test_登录成功后回到原来要去的页面(db, sent):
    async with site(db) as client:
        await _register(client, "a@example.com")
        await client.post("/logout")
        moved = await client.post("/login", data={"email": "a@example.com",
                                                 "password": PASSWORD,
                                                 "next": "/usage"})
    assert moved.headers["location"] == "/usage"


@scenario
async def test_登录页不把用户送到站外(db, sent):
    """`?next=https://evil.example` 不能把我们刚输过密码的用户送出去。"""
    async with site(db) as client:
        await _register(client, "a@example.com")
        await client.post("/logout")
        moved = await client.post("/login", data={"email": "a@example.com",
                                                 "password": PASSWORD,
                                                 "next": "https://evil.example/x"})
    assert moved.headers["location"] == "/dashboard"


# ---------------------------------------------------------------- 验证邮箱


@scenario
async def test_验证邮箱后体验次数到账(db, sent):
    async with site(db) as client:
        await _register(client, "a@example.com")
        user_id = _user_id(db, "a@example.com")
        assert _balance(db, user_id) == 0

        # 没验证的时候，概览上有一条独立的提示和重发入口
        before = await client.get("/dashboard")
        assert "邮箱还没验证" in before.text
        assert "/verify/resend" in before.text

        await _verify(client, sent)
        home = await client.get("/dashboard?verified=1")

    assert "10 次 Plus 体验已经到账" in home.text
    assert "邮箱还没验证" not in home.text
    assert _balance(db, user_id) == 10
    # 清单只勾真实完成的步骤：注册 → 已验证 → 还没发出第一条消息
    assert "开始使用 · 还差 1 步" in home.text


@scenario
async def test_坏掉的验证链接回一个页面而不是JSON(db):
    async with site(db) as client:
        page = await client.get("/verify?token=no-such-token")

    assert page.status_code == 400
    assert page.headers["content-type"].startswith("text/html")
    assert "这个链接用不了" in page.text


@scenario
async def test_验证邮件发不出去时如实告诉用户(db, monkeypatch):
    """SMTP 没配好时不能假装成功：用户会一直等一封不会来的信。"""
    from chatshare.site.mailer import MailError

    async def refuse(to, link):
        raise MailError("邮件服务未配置")

    monkeypatch.setattr(auth.mailer, "send_verify", refuse)

    async with site(db) as client:
        created = await client.post("/register",
                                   data={"email": "a@example.com", "password": PASSWORD})
        assert created.status_code == 303
        home = await client.get(created.headers["location"])

    assert "验证邮件没能发出去" in home.text


# ---------------------------------------------------------------- 商店


@scenario
async def test_商店页显示真实价格(db):
    await offers.sync(db)
    async with site(db) as client:
        page = await client.get("/store")

    assert page.status_code == 200
    # 默认落在 Plus 5 人车 30 天（PRD Q47）
    assert templates.money(offers.price_of("plus", 5, 30)) in page.text
    assert templates.money(offers.price_of("plus", 3, 30)) in page.text
    assert templates.money(offers.price_of("plus", 1, 30)) in page.text
    assert "5 人拼车" in page.text
    # 7 天和 90 天折在「其他时长」里，不默认展开
    assert templates.money(offers.price_of("plus", 5, 7)) not in page.text
    assert templates.money(offers.price_of("plus", 5, 90)) not in page.text
    # 默认推荐落在 Plus 5 人车 30 天（PRD Q47）
    assert "最便宜" in page.text


@scenario
async def test_售罄的车型照常列出并说明(db):
    """号池是空的，所以每个车型都售罄。入口置灰但保留，不让它整个消失。"""
    await offers.sync(db)
    async with site(db) as client:
        page = await client.get("/store")

    assert "5 人拼车" in page.text
    assert "暂时售罄" in page.text
    # 售罄时不给下单入口，但车型和说明都还在
    assert 'name="offer_id" value="plus-5-30d"' not in page.text


@scenario
async def test_有空位时给出去付款入口(db, seed):
    await offers.sync(db)
    seed()
    async with site(db) as client:
        page = await client.get("/store")

    assert 'action="/checkout"' in page.text
    assert 'name="offer_id" value="plus-5-30d"' in page.text
    assert "暂时售罄" not in page.text


@scenario
async def test_到货提醒在下次打开商品页时出现(db, seed):
    """PRD Q44：不发邮件，下次打开商品页时如果是关注过的车型有空位就提示。"""
    await offers.sync(db)
    async with site(db) as client:
        # 号池是空的：这里是售罄的，于是关注 5 人车
        await client.get("/store?tier=plus&days=30&watch=5")
        assert "你关注的车型有空位了" not in (await client.get("/store")).text

        # 来了一个新号，5 人车有空位了
        seed()
        arrived = await client.get("/store?tier=plus&days=30")

    assert "你关注的车型有空位了" in arrived.text
    assert "5 人拼车" in arrived.text


# ---------------------------------------------------------------- 概览首屏


@scenario
async def test_概览首屏不访问上游且数据直接写在HTML里(db, sent, seed, monkeypatch):
    """PRD 03 的硬要求。两件事一起测：数据在 HTML 里，而且没碰上游。"""

    def explode(*args, **kwargs):
        raise AssertionError("概览首屏不应该访问上游")

    # 只要有任何代码试图开一个上游会话，这个测试就会炸。
    monkeypatch.setattr("chatshare.upstream.client._session", explode)

    await offers.sync(db)
    seed(plan="plus")
    async with site(db) as client:
        await _register(client, "buyer@example.com")
        order_id = await _buy(db, _user_id(db, "buyer@example.com"), "plus-5-30d", "txn-1")
        home = await client.get("/dashboard")
        orders_page = await client.get("/orders")
        usage_page = await client.get("/usage")

    assert home.status_code == 200
    # 权益、车型、状态、入口全部是服务端渲染出来的
    assert "Plus · 5 人拼车" in home.text
    assert "服务正常" in home.text
    assert "进入聊天" in home.text
    # 首屏不等前端再取数：页面上没有脚本，也没有任何 fetch
    assert "<script" not in home.text
    assert "fetch(" not in home.text
    assert "XMLHttpRequest" not in home.text

    # 订单页和使用记录页把真实数据摆出来（订单号可复制，请求号可复制）
    assert order_id in orders_page.text
    assert "已付款" in orders_page.text
    assert templates.money(offers.price_of("plus", 5, 30)) in orders_page.text
    assert "Plus · 5 人拼车" in usage_page.text
    assert "暂时无法获取" in usage_page.text


@scenario
async def test_从收银台回来看见已开通(db, sent, seed):
    """`/pay/return` 会跳到 /orders?focus=<订单号>，这一页要把那一笔标出来。"""
    await offers.sync(db)
    seed(plan="plus")
    async with site(db) as client:
        await _register(client, "buyer@example.com")
        order_id = await _buy(db, _user_id(db, "buyer@example.com"), "plus-5-30d", "txn-1")

        back = await client.get(f"/orders?focus={order_id}")

    assert "已开通，可以直接使用" in back.text
    assert 'class="focused"' in back.text


@scenario
async def test_到期前七天给提醒条(db, sent, seed):
    await offers.sync(db)
    seed(plan="plus")
    async with site(db) as client:
        await _register(client, "buyer@example.com")
        await _buy(db, _user_id(db, "buyer@example.com"), "plus-5-30d", "txn-1")
        await client.get("/dashboard")

    # 到期时间从库里读：首购加赠（30 天拼车送 3 天）也在里面，测试不去猜它。
    ends_at = _ends_at(db, "buyer@example.com")

    with clock.frozen(ends_at - 7 * clock.DAY):
        async with site(db) as client:
            await client.post("/login", data={"email": "buyer@example.com",
                                             "password": PASSWORD})
            home = await client.get("/dashboard")

    assert "还有 7 天到期" in home.text

    with clock.frozen(ends_at + clock.HOUR):
        async with site(db) as client:
            await client.post("/login", data={"email": "buyer@example.com",
                                             "password": PASSWORD})
            expired = await client.get("/dashboard")

    # 卡片变灰，主按钮只剩续费；席位还在保留期里
    assert "已到期" in expired.text
    assert "天内续费可以保留原席位" in expired.text
    assert "进入聊天" not in expired.text

    # 保留期也过了：卡片仍然在，改成「再次购买」，Free 入口照旧
    with clock.frozen(ends_at + 10 * clock.DAY):
        async with site(db) as client:
            await client.post("/login", data={"email": "buyer@example.com",
                                             "password": PASSWORD})
            lapsed = await client.get("/dashboard")

    assert "席位已经释放" in lapsed.text
    assert "再次购买" in lapsed.text
    assert "进入 Free" in lapsed.text


@scenario
async def test_没有权益时主按钮是用体验次数(db, sent):
    async with site(db) as client:
        await _register(client, "a@example.com")
        await _verify(client, sent)
        home = await client.get("/dashboard")

    assert "用 Plus 体验（剩余 10 次）" in home.text
    # Free 入口一直在，不因为没付费就看不见
    assert "进入 Free" in home.text


@scenario
async def test_开始使用清单可以不再显示(db, sent):
    async with site(db) as client:
        await _register(client, "a@example.com")
        assert "开始使用" in (await client.get("/dashboard")).text

        await client.post("/dashboard/checklist")
        assert "开始使用" not in (await client.get("/dashboard")).text


# ---------------------------------------------------------------- 账户、使用记录、福利


@scenario
async def test_登录后的页面都能打开(db, sent, seed):
    await offers.sync(db)
    seed(plan="plus")
    async with site(db) as client:
        await _register(client, "a@example.com")
        await _verify(client, sent)
        for path in ("/dashboard", "/store", "/help", "/account", "/orders",
                     "/usage", "/benefits", "/account/delete", "/"):
            page = await client.get(path)
            assert page.status_code == 200, (path, page.status_code)


@scenario
async def test_使用记录里能看见体验次数的来去(db, sent):
    async with site(db) as client:
        await _register(client, "a@example.com")
        await _verify(client, sent)
        page = await client.get("/usage")

    assert "当前余额 10 次" in page.text
    assert "新用户赠送" in page.text
    # 没有付费权益时深度研究额度如实说没有，不显示一个 0
    assert "还没有付费权益" in page.text


@scenario
async def test_签到一次到账三次(db, sent):
    async with site(db) as client:
        await _register(client, "a@example.com")
        await _verify(client, sent)

        done = await client.post("/benefits/checkin")
        assert done.status_code == 303
        page = await client.get(done.headers["location"])
        assert "到账了 3 次 Plus 体验" in page.text
        assert _balance(db, _user_id(db, "a@example.com")) == 13

        # 同一天再点一次不发第二次奖
        again = await client.post("/benefits/checkin", follow_redirects=True)
        assert "今天已经签过了" in again.text
        assert _balance(db, _user_id(db, "a@example.com")) == 13


@scenario
async def test_活动码写错回一句人话(db, sent):
    async with site(db) as client:
        await _register(client, "a@example.com")
        bad = await client.post("/account/promo", data={"code": "no-such-code"})
        assert bad.status_code == 303
        page = await client.get(bad.headers["location"])

    assert "活动码无效" in page.text


@scenario
async def test_账户页显示设备和登录记录(db, sent):
    async with site(db) as client:
        await _register(client, "a@example.com")
        await client.get("/account")
        page = await client.get("/account")

    assert "a@example.com" in page.text
    assert "本机" in page.text
    assert "最近登录记录" in page.text


@scenario
async def test_注销要密码和确认词都在(db, sent):
    async with site(db) as client:
        await _register(client, "a@example.com")

        # 确认词不对：账号不动
        wrong_word = await client.post("/account/delete",
                                       data={"password": PASSWORD, "confirm": "注销"})
        assert wrong_word.status_code == 400
        assert "确认词" in wrong_word.text

        # 密码不对：账号不动
        wrong_pw = await client.post("/account/delete",
                                     data={"password": "not-the-password",
                                           "confirm": "注销账号"})
        assert wrong_pw.status_code == 400
        assert "密码不正确" in wrong_pw.text
        assert (await client.get("/dashboard")).status_code == 200

        # 两样都对：进入等待期，所有设备下线
        asked = await client.post("/account/delete",
                                  data={"password": PASSWORD, "confirm": "注销账号"})
        assert asked.status_code == 303
        assert (await client.get("/dashboard")).status_code == 303

    with db.read() as conn:
        status = conn.execute("SELECT status FROM users WHERE email=?",
                              ("a@example.com",)).fetchone()["status"]
    assert status == "pending_deletion"


@scenario
async def test_撤销注销把账号恢复回来(db, sent, monkeypatch):
    """撤销链接发不出去也不能让用户没有回头路——所以等待期靠令牌撤销。"""
    from chatshare.site import mailer

    async def refuse(to, subject, body):
        raise mailer.MailError("邮件服务未配置")

    monkeypatch.setattr(mailer, "send", refuse)

    async with site(db) as client:
        await _register(client, "a@example.com")
        asked = await client.post("/account/delete",
                                  data={"password": PASSWORD, "confirm": "注销账号"})
        token = _token(asked.headers["location"])

        back = await client.get(f"/account/delete/cancel?token={token}")
        assert back.status_code == 200
        assert "已经撤销" in back.text

        # 撤销之后能重新登录
        assert (await client.post("/login", data={"email": "a@example.com",
                                                  "password": PASSWORD})).status_code == 303

    with db.read() as conn:
        assert conn.execute("SELECT status FROM users WHERE email=?",
                            ("a@example.com",)).fetchone()["status"] == "active"


# ---------------------------------------------------------------- 落地页与样式


@scenario
async def test_落地页点出隔离这个卖点(db):
    async with site(db) as client:
        page = await client.get("/")

    assert "互相看不见" in page.text
    assert "不用翻墙" in page.text


@scenario
async def test_帮助页写清重要内容要自己另存(db):
    async with site(db) as client:
        page = await client.get("/help")

    assert "重要内容请自己另存一份" in page.text
    assert "再也打不开" in page.text
    # 拼车关闭的功能要说明白，不是悄悄消失（PRD 第 54 题）
    assert "拼车关闭了哪些功能" in page.text


@scenario
async def test_样式表由站点自己提供(db):
    async with site(db) as client:
        page = await client.get("/assets/site.css")
        # 后台页面写死了 app.py 挂载点的那个地址，也要能拿到
        mounted = await client.get("/static/site.css")

    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/css")
    assert "--brand" in page.text
    assert mounted.status_code == 200
    assert mounted.text == page.text
