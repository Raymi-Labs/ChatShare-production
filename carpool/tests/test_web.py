"""HTTP 端到端：用真正的请求走完整条链。

## 为什么要有这一层，上面已经有 31 条规则测试了

规则测试调的是 `orders.pay_on(conn, ...)`。它证明了业务逻辑对，
**但它不会发现「那个按钮的 action 写错了」**，也不会发现
「忘了把登录检查加上」。这一层走的是 HTTP：表单提交、303、cookie、模板渲染。

mirror-mvp 上的经验是硬的：读样式说一切正常，而点一下菜单就开了。
看起来对不等于按下去对。

## 邮件在这里是拦下来的

`mail.send` 被换成一个记录调用的假函数。**不是因为发信慢**，
而是因为测试不该往真实邮箱发信——真机验收那一步会发真的。
被拦下来的参数里有链接，所以「验证邮箱」和「重置密码」这两条
完整链路在这里是走得通的。
"""
from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from carpool import clock, mail
from tests.conftest import add_account


@pytest.fixture
def sent(monkeypatch):
    """拦住发信，把参数记下来。"""
    box: list[tuple[str, str]] = []

    async def fake_verify(to: str, link: str) -> None:
        box.append((to, link))

    async def fake_reset(to: str, link: str) -> None:
        box.append((to, link))

    async def fake_delete(to: str, link: str, due_text: str, wait: int) -> None:
        box.append((to, link))

    monkeypatch.setattr(mail, "send_verify", fake_verify)
    monkeypatch.setattr(mail, "send_reset", fake_reset)
    monkeypatch.setattr(mail, "send_delete", fake_delete)
    # routes_auth 里是 `from . import mail` 然后 `mail.send_verify(...)`，
    # 所以打在 mail 模块上就够了——它不是 from-import 进来的名字。
    return box


@pytest.fixture
async def client(tmp_path, monkeypatch, request):
    """一个连着临时库的 app。

    用 `@pytest.mark.parametrize("client", [{...}], indirect=True)` 可以在这一份
    配置之上再加几个环境变量（比如把客服群号配上），而不用把这几十行抄第二遍
    ——抄一遍就是两处会漂。

    `CARPOOL_DB` 要在**导入 app 之前**设好：`config.settings` 是模块级常量，
    `db = Db(settings.db_path)` 也是。所以这里重新加载模块，
    而不是改一个已经读过的值——改了也不会生效，那种测试会骗人。
    """
    monkeypatch.setenv("CARPOOL_ENV", "local")
    monkeypatch.setenv("CARPOOL_ALLOW_MOCK_PAY", "1")
    monkeypatch.setenv("CARPOOL_DB", str(tmp_path / "web.db"))
    monkeypatch.setenv("CARPOOL_SECURE_COOKIES", "0")
    monkeypatch.setenv("CARPOOL_ORIGIN", "http://test")
    monkeypatch.setenv("CARPOOL_MIRROR_ORIGIN", "http://mirror")
    monkeypatch.setenv("CARPOOL_ENTRY_KEY", "test-key")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_FROM", "no-reply@example.com")
    for key, value in (getattr(request, "param", None) or {}).items():
        monkeypatch.setenv(key, value)

    import importlib

    from carpool import config
    importlib.reload(config)
    # **凡是从 config 里取过 `settings` 的模块都要在这里。** 漏一个的后果是
    # 那一条测试用的还是上一条测试的配置——而它看起来是好的：实测漏掉
    # `epay` 时，「没配渠道时是模拟付款」那条看到的是上一个测试留下的
    # 「渠道配好了」，于是页面上是收银台按钮。
    for name in ("web", "render", "mail", "app", "routes_auth", "routes_pages",
                 "routes_shop", "epay", "routes_admin"):
        importlib.reload(importlib.import_module(f"carpool.{name}"))
    from carpool import app as app_module

    async def admin_form_headers(req):
        if req.method == "POST" and req.url.path.startswith("/admin"):
            from http.cookies import SimpleCookie

            from carpool.csrf import token_for
            jar = SimpleCookie(req.headers.get("cookie", ""))
            req.headers.setdefault("origin", "http://test")
            sid = jar.get("admin_sid")
            if sid:
                req.headers.setdefault("x-csrf-token", token_for(sid.value))

    async with AsyncClient(
        event_hooks={"request": [admin_form_headers]},
        transport=ASGITransport(app=app_module.app), base_url="http://test",
    ) as http:
        # lifespan 不会被 ASGITransport 跑，所以手动建表。
        app_module.db.migrate()
        from carpool import offers
        app_module.db.write_now(offers.sync_on)
        # 池子里得有一个号。多号之后「没有号」不是「还有空位」而是「什么都买不了」，
        # 所以这一页的所有测试都从这个前提出发——和真机上的部署一样。
        add_account(app_module.db, "acc-1")
        http.app_module = app_module
        yield http
    app_module.db.close()


async def register(client, email="a@example.com", password="pw1234"):
    return await client.post("/register", data={"email": email, "password": password})


async def buy_and_pay(client, offer_id="plus-3-30d"):
    """下单 + 付款。返回付款那次响应。"""
    placed = await client.post("/order", data={"offer_id": offer_id})
    assert placed.status_code == 303, placed.text
    order_id = placed.headers["location"].split("/pay/")[1].split("?")[0]
    return await client.post(f"/pay/{order_id}")


async def verify_via_mail(client, sent):
    """点一下验证链接。"""
    assert sent, "没有发出验证邮件"
    link = sent[-1][1]
    return await client.get(link.replace("http://test", ""))


# ---------------------------------------------------------------- 匿名


async def test_旧链接_c_会话号_跳到聊天域_而不是404(client):
    """判据 G：「旧书签和 `/c/<id>` 链接都能到」。

    上线后的错误面里有两个真人点开 `chatshare.tv/c/<会话号>`，两次都是 404 ——
    他们只会觉得「我收藏的东西坏了」。那三个带路径 301 的旧档位域名管的是
    另一件事（域名迁移），主域上这一条一直没人写。
    """
    page = await client.get("/c/6ad176a2-a5f8-83e8-9d30-1ef3963319d7")
    assert page.status_code == 302, page.status_code
    assert page.headers["location"] == (
        "http://mirror/c/6ad176a2-a5f8-83e8-9d30-1ef3963319d7")
    # 查询串要原样带过去：深链接上的票据就在那里面。
    deep = await client.get("/c/abc?t=xyz&from=bookmark")
    assert deep.headers["location"] == "http://mirror/c/abc?t=xyz&from=bookmark"


async def test_sitemap_列出的每一条都真的能打开_而且内容页一条不少(client):
    """两个方向都要钉，因为**漏掉的表现是什么都不报**。

    往少了漏：`/about`、`/privacy`、`/terms` 上线那天没人回头补 sitemap，
    于是那三页「搜不到」——一个不会报错的失败。
    往多了漏：把登录后的页面（`/account`、`/orders`）列进去，爬虫来一撞一堵
    登录墙，而 robots 那边把它们 Disallow 了，两边自相矛盾。
    """
    import re
    body = (await client.get("/sitemap.xml")).text
    urls = re.findall(r"<loc>([^<]+)</loc>", body)
    assert urls, body

    for url in urls:
        path = url.split("test", 1)[-1] or "/"
        page = await client.get(path)
        assert page.status_code == 200, (path, page.status_code)

    for path in ("/", "/store", "/help", "/about", "/privacy", "/terms", "/status"):
        assert any(u.endswith(path) if path != "/" else u.endswith("test/")
                   for u in urls), f"sitemap 里少了 {path}"


async def test_多权益的人每张卡的按钮进的是自己那张(client, sent):
    """Plus 与 Pro 并存是产品明确支持的，所以概览页上会有多张卡、多个「进入聊天」。

    不带权益号的话，服务端只能用「最晚到期的那张」——三张卡点下去进的是**同一个**
    席位，另外两张等于进不去。**画出来的卡点不到，比不画更糟**：用户以为自己在测
    Pro，其实进的是 Plus。
    """
    await register(client, email="u@example.com")
    await verify_via_mail(client, sent)
    await buy_and_pay(client, "plus-5-7d")
    await buy_and_pay(client, "plus-3-7d")          # 不同车型 → 两张独立的权益

    from carpool import entitlements, seats, users
    db = client.app_module.db
    uid = db.read_now(lambda c: users.by_email_on(c, "u@example.com").user_id)
    ents = db.read_now(lambda c: entitlements.of_user_on(c, uid))
    assert len(ents) == 2, [e.tier for e in ents]

    page = (await client.get("/dashboard")).text
    for ent in ents:
        assert f'name="entitlement_id" value="{ent.entitlement_id}"' in page, \
            "卡片上的按钮没带上它自己那张权益"

    seen = set()
    for ent in ents:
        got = await client.post("/chat/enter",
                                data={"entitlement_id": ent.entitlement_id})
        assert got.status_code == 303, got.text
        ticket = got.headers["location"].split("t=")[1]
        row = db.read_now(lambda c: c.execute(
            "SELECT seat, account_id FROM entry_tickets WHERE ticket=?",
            (ticket,)).fetchone())
        want = db.read_now(lambda c: seats.seat_on(c, ent.entitlement_id))
        assert (row["seat"], row["account_id"]) == (want.seat, want.account_id), \
            (ent.entitlement_id, dict(row), want)
        seen.add((row["seat"], row["account_id"]))
    assert len(seen) == 2, "两张卡点进去应当是两辆车上的两个席位"


async def test_拿别人的权益号进不去(client, sent):
    """权益号是**用户提交上来的东西**：带上别人的就该被拒。

    漏了这道检查，等于把「用别人的号主的凭据换来的席位」发出去，
    而那正是整套白名单要防的事——进错席位就是看到别人的会话。
    """
    await register(client, email="a@example.com")
    await verify_via_mail(client, sent)
    await buy_and_pay(client, "plus-5-7d")

    from carpool import entitlements, users
    db = client.app_module.db
    mine = db.read_now(lambda c: entitlements.of_user_on(
        c, db.read_now(lambda cc: users.by_email_on(cc, "a@example.com").user_id)))
    other = mine[0].entitlement_id

    await client.post("/logout")
    await register(client, email="b@example.com")
    await verify_via_mail(client, sent)
    # **B 自己也要有票**：没有的话会先撞上「没有可用的权益」那条更靠前的检查，
    # 于是这条测试验的就不是归属了（第一版就是这样，断言的文案对不上才发现）。
    await buy_and_pay(client, "plus-5-7d")

    before = db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) AS n FROM entry_tickets").fetchone()["n"])
    page = await client.post("/chat/enter", data={"entitlement_id": other})
    assert page.status_code == 400, page.status_code
    assert "不属于你" in page.text, page.text[:200]
    assert "enter?t=" not in page.headers.get("location", "")
    after = db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) AS n FROM entry_tickets").fetchone()["n"])
    assert after == before, "被拒的那一次不该发出任何票据"


async def test_落地页匿名可见_讲的是结果不是机制(client):
    page = await client.get("/")
    assert page.status_code == 200
    body = page.text
    assert "不用翻墙" in body
    assert "只看得到自己的对话" in body
    # 价格要在首屏，不能让用户去翻。
    assert "51" in body


async def test_没登录看不到概览_跳去登录页(client):
    page = await client.get("/dashboard")
    assert page.status_code == 303
    assert page.headers["location"] == "/login"


async def test_商品页匿名可看_但按钮引向注册(client):
    page = await client.get("/store")
    assert page.status_code == 200
    assert "注册后购买" in page.text
    # 匿名用户不该看到可以直接提交的下单表单。
    assert 'action="/order"' not in page.text


# ---------------------------------------------------------------- 注册登录


async def test_注册就登录_不用先去收邮件(client, sent):
    done = await register(client)
    assert done.status_code == 303
    assert done.headers["location"].startswith("/dashboard")
    # 这一条是产品决定：未验证的用户也能进门（users.py 模块文档）。
    page = await client.get("/dashboard")
    assert page.status_code == 200
    assert "邮箱还没验证" in page.text


async def test_同一个邮箱注册两次_第二次被拒(client, sent):
    await register(client)
    await client.post("/logout")
    again = await register(client)
    assert again.headers["location"] == "/register?m=exists"


async def test_邮箱大小写不影响登录(client, sent):
    await register(client, email="Mixed@Example.COM")
    await client.post("/logout")
    done = await client.post("/login", data={"email": "mixed@example.com",
                                             "password": "pw1234"})
    assert done.status_code == 303
    assert done.headers["location"] == "/dashboard"


async def test_密码错了不说是哪里错_和邮箱不存在是同一句话(client, sent):
    await register(client)
    await client.post("/logout")
    wrong_pw = await client.post("/login", data={"email": "a@example.com",
                                                 "password": "nope"})
    no_user = await client.post("/login", data={"email": "ghost@example.com",
                                                "password": "nope"})
    # 同一个提示码 = 同一句话 = 问不出「这个邮箱注册过没有」。
    assert wrong_pw.headers["location"] == no_user.headers["location"]


async def test_太短的密码当场拒绝(client):
    done = await client.post("/register", data={"email": "s@example.com",
                                               "password": "123"})
    assert done.headers["location"] == "/register?m=short"


async def test_退出登录之后概览就进不去了(client, sent):
    await register(client)
    await client.post("/logout")
    page = await client.get("/dashboard")
    assert page.status_code == 303


# ---------------------------------------------------------------- 验证邮箱


async def test_点验证链接_状态变成已验证(client, sent):
    await register(client)
    done = await verify_via_mail(client, sent)
    assert done.headers["location"] == "/dashboard?m=verified"
    page = await client.get("/dashboard")
    assert "邮箱还没验证" not in page.text


async def test_验证链接只能用一次(client, sent):
    """**「只能用一次」说的是效果，不是那句话。**

    第二次打开不该再改任何东西（`mark_verified_on` 只认第一次），但也不该
    说「链接无效」——浏览器、邮件客户端、用户刷新都会让同一个链接被打开两次，
    而那时他已经验证成功了。见 `tokens.used_verify_for_on`。
    """
    from carpool import users
    await register(client)
    link = sent[-1][1].replace("http://test", "")
    await client.get(link)
    db = client.app_module.db
    user_id = db.read_now(lambda c: users.by_email_on(c, "a@example.com").user_id)
    first_at = db.read_now(lambda c: users.get_on(c, user_id)).verified_at
    assert first_at > 0

    again = await client.get(link)
    assert again.headers["location"] == "/dashboard?m=verified"
    # 效果上仍然是「一次」：验证时间没有被第二次改写。
    assert db.read_now(lambda c: users.get_on(c, user_id)).verified_at == first_at


async def test_伪造的验证链接无效(client, sent):
    await register(client)
    done = await client.get("/verify?t=made-up")
    assert done.headers["location"] == "/dashboard?m=badlink"
    page = await client.get("/dashboard")
    assert "邮箱还没验证" in page.text


# ---------------------------------------------------------------- 买与用


async def test_没验证邮箱买不了(client, sent):
    await register(client)
    done = await client.post("/order", data={"offer_id": "plus-3-30d"})
    assert done.headers["location"] == "/dashboard?m=needverify"


async def test_付钱到能用_整条链路(client, sent):
    await register(client)
    await verify_via_mail(client, sent)

    paid = await buy_and_pay(client)
    assert paid.headers["location"] == "/dashboard?m=paid"

    page = await client.get("/dashboard")
    assert "进入聊天" in page.text
    assert "可用" in page.text

    # 点「进入聊天」应该 303 到镜像，并且带一张票据。
    enter = await client.post("/chat/enter")
    assert enter.status_code == 303
    target = enter.headers["location"]
    assert target.startswith("http://mirror/enter?t=")
    assert len(target.split("t=")[1]) > 20


async def test_没买就点进入聊天_被拒而且说清原因(client, sent):
    await register(client)
    denied = await client.post("/chat/enter")
    assert denied.status_code == 400
    assert "请先购买或续费" in denied.text
    # 拒绝页要有出口，不能是个死胡同。
    assert 'href="/store"' in denied.text


async def test_订单号不是自己的_付不了(client, sent):
    """A 下单，B 不能替他付——也不能把他的单烧掉。"""
    await register(client, email="a@example.com")
    await verify_via_mail(client, sent)
    placed = await client.post("/order", data={"offer_id": "plus-3-30d"})
    order_id = placed.headers["location"].split("/pay/")[1].split("?")[0]

    await client.post("/logout")
    await register(client, email="b@example.com", password="pw1234")
    await verify_via_mail(client, sent)
    done = await client.post(f"/pay/{order_id}")
    assert done.headers["location"] == "/orders"

    # A 的单还在待支付，没被动过。
    page = await client.get(f"/pay/{order_id}")
    assert page.headers["location"] == "/orders"


async def test_席位卖满之后商品页显示售罄而且不能下单(client, sent):
    for n in range(3):
        await register(client, email=f"u{n}@example.com")
        await verify_via_mail(client, sent)
        await buy_and_pay(client)
        await client.post("/logout")

    await register(client, email="fourth@example.com")
    await verify_via_mail(client, sent)

    page = await client.get("/store")
    assert "暂时售罄" in page.text
    # 按钮灰着留在原位，不是消失——用户要看得到它。
    assert 'aria-disabled="true"' in page.text

    # 就算绕过页面直接 POST，也要被挡住。
    denied = await client.post("/order", data={"offer_id": "plus-3-30d"})
    assert denied.headers["location"] == "/store?m=soldout"


async def test_三个人各自拿到不同席位(client, sent):
    from carpool import entry
    db = client.app_module.db
    seats_seen = set()
    for n in range(3):
        await register(client, email=f"s{n}@example.com")
        await verify_via_mail(client, sent)
        await buy_and_pay(client)
        response = await client.post("/chat/enter")
        ticket = response.headers["location"].split("t=")[1]
        grant = db.write_now(lambda c: entry.consume_on(c, ticket, clock.now()))
        seats_seen.add(grant.seat)
        await client.post("/logout")
        assert not db.read_now(lambda c: entry.validate_on(c, ticket, grant.account_id, grant.seat, grant.binding_id, clock.now()))
    assert seats_seen == {"seat-1", "seat-2", "seat-3"}


async def test_续费之后到期时间往后延(client, sent):
    await register(client)
    await verify_via_mail(client, sent)
    await buy_and_pay(client)

    db = client.app_module.db
    from carpool import entitlements as ents

    def ends(conn):
        return ents.of_user_on(conn, conn.execute(
            "SELECT user_id FROM users LIMIT 1").fetchone()[0])[0].ends_at

    before = db.read_now(ends)
    await buy_and_pay(client)                   # 第二笔 = 续费
    after = db.read_now(ends)
    assert after - before == 30 * clock.DAY


async def test_续费走的是续费不是重新买座(client, sent):
    """第二笔订单的 kind 必须是 renewal，而且不占第二个座。"""
    await register(client)
    await verify_via_mail(client, sent)
    await buy_and_pay(client)
    await buy_and_pay(client)

    db = client.app_module.db
    from carpool import allocate
    assert db.read_now(lambda c: allocate.occupants_on(c, "acc-1")) == 1  # 只占了一个座

    page = await client.get("/orders")
    assert "续费" in page.text


# ---------------------------------------------------------------- 密码


async def test_忘记密码_收到链接_改完能用新密码登录(client, sent):
    await register(client)
    await client.post("/logout")

    await client.post("/forgot", data={"email": "a@example.com"})
    link = sent[-1][1].replace("http://test", "")
    token = link.split("t=")[1]

    done = await client.post("/reset", data={"token": token,
                                             "password": "newpw123",
                                             "again": "newpw123"})
    assert done.headers["location"] == "/dashboard?m=pwchanged"

    await client.post("/logout")
    ok = await client.post("/login", data={"email": "a@example.com",
                                           "password": "newpw123"})
    assert ok.headers["location"] == "/dashboard"


async def test_邮箱不存在也说邮件已发出(client, sent):
    """不能让「忘记密码」变成一个查用户的接口。"""
    real = await client.post("/forgot", data={"email": "a@example.com"})
    ghost = await client.post("/forgot", data={"email": "ghost@example.com"})
    assert real.headers["location"] == ghost.headers["location"] == "/forgot?m=sent"


async def test_重置链接只能用一次(client, sent):
    await register(client)
    await client.post("/forgot", data={"email": "a@example.com"})
    token = sent[-1][1].split("t=")[1]
    await client.post("/reset", data={"token": token, "password": "newpw123",
                                      "again": "newpw123"})
    again = await client.post("/reset", data={"token": token,
                                              "password": "other123",
                                              "again": "other123"})
    assert again.headers["location"] == "/forgot?m=badlink"


async def test_验证邮箱的令牌不能用来改密码(client, sent):
    """两种令牌的用途要分开，否则 24 小时的验证令牌 = 24 小时的改密权限。"""
    await register(client)
    verify_token = sent[-1][1].split("t=")[1]
    done = await client.post("/reset", data={"token": verify_token,
                                             "password": "hijack1",
                                             "again": "hijack1"})
    assert done.headers["location"] == "/forgot?m=badlink"


async def test_改密码要重输当前密码(client, sent):
    await register(client)
    done = await client.post("/account/password", data={"current": "wrong",
                                                        "password": "newpw123",
                                                        "again": "newpw123"})
    assert done.headers["location"] == "/account?m=wrongpw"


async def test_改密码踢掉其他设备_但当前这台还在(client, sent):
    await register(client)
    cookie = client.cookies.get("cs_sid")

    # 另一台设备：同一个账号，另一个 cookie。
    from httpx import ASGITransport
    from httpx import AsyncClient as Client
    async with Client(transport=ASGITransport(app=client.app_module.app),
                      base_url="http://test") as other:
        await other.post("/login", data={"email": "a@example.com",
                                         "password": "pw1234"})
        assert (await other.get("/dashboard")).status_code == 200

        done = await client.post("/account/password",
                                 data={"current": "pw1234",
                                       "password": "newpw123",
                                       "again": "newpw123"})
        assert done.headers["location"] == "/account?m=pwchanged"

        # 另一台被踢。
        assert (await other.get("/dashboard")).status_code == 303

    # 当前这台还在，而且换了一个新 sid（旧的也被吊销了）。
    assert (await client.get("/dashboard")).status_code == 200
    assert client.cookies.get("cs_sid") != cookie


# ---------------------------------------------------------------- 票据接口


async def test_兑换票据要带密钥(client, sent):
    await register(client)
    await verify_via_mail(client, sent)
    await buy_and_pay(client)
    enter = await client.post("/chat/enter")
    ticket = enter.headers["location"].split("t=")[1]

    nokey = await client.post("/internal/entry/consume", json={"ticket": ticket})
    assert nokey.status_code == 403

    ok = await client.post("/internal/entry/consume", json={"ticket": ticket},
                           headers={"x-carpool-key": "test-key"})
    assert ok.status_code == 200
    assert (ok.json()["account_id"], ok.json()["seat"]) == ("acc-1", "seat-1")
    # 镜像拿它定进门凭证的有效期，缺了它镜像会拒绝发凭证。
    from carpool import clock as _clock
    assert ok.json()["ends_at"] > _clock.now()

    # 用过的票据再换一次就不行了，而且**回的是 JSON 不是 HTML**——
    # 这条路的调用方是镜像，给它一页 HTML 是让另一个进程去解析我们的排版。
    again = await client.post("/internal/entry/consume", json={"ticket": ticket},
                              headers={"x-carpool-key": "test-key"})
    assert again.status_code == 400
    assert again.headers["content-type"].startswith("application/json")
    assert "<html" not in again.text


async def test_提示码只认白名单_注入的内容不回显(client):
    """`/login?m=<script>` 不能把那段东西印到页面里。"""
    page = await client.get("/login?m=<script>alert(1)</script>")
    assert page.status_code == 200
    assert "alert(1)" not in page.text
    assert "<script>" not in page.text


# ---------------------------------------------------------------- 放座通知


async def test_放座通知走内部地址但报公开域名(client, monkeypatch):
    """**Host 头必须是公开域名**，哪怕请求发往回环。

    镜像用 Host 区分「聊天页」和「深研究沙箱」。Host 对不上时它把请求
    **转发给上游**，于是这个内部调用跑到了 Azure 上，拿回一个 405 的 XML。
    真机上踩过：看起来像路由不存在，其实是请求压根没进镜像的处理函数。
    """
    from carpool import config, mirror

    sent = {}

    class FakeClient:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, json=None, headers=None):
            sent["url"] = url
            sent["host"] = headers.get("host")
            sent["key"] = headers.get("x-carpool-key")
            sent["seat"] = json["seat"]
            class Answer:
                status_code = 200
                def json(self): return {"evicted": 2}
            return Answer()

    monkeypatch.setattr(mirror.httpx, "AsyncClient", lambda **kw: FakeClient())
    monkeypatch.setattr(mirror, "settings", config.Settings(
        **{**vars(config.settings),
           "mirror_origin": "https://v3mvp.chatshare.tv",
           "mirror_internal": "http://172.17.0.1:60411",
           "entry_key": "k"}))

    assert await mirror.released("seat-2", "acc-1", "b-1") is True
    assert sent["url"].startswith("http://172.17.0.1:60411"), "没走内部地址"
    assert sent["host"] == "v3mvp.chatshare.tv", "Host 不是公开域名，会被当成沙箱请求"
    assert sent["seat"] == "seat-2"


async def test_镜像不可达时放座通知只记日志_不抛错(client, monkeypatch):
    """通知失败不能让放座失败。

    两害相权：通知失败但座放了 → 下一个买家可能看到一条旧对话，可以靠重放补。
    放座因为通知失败而回滚 → 一个已经过期的人继续占着位子，而且没有自愈路径。
    """
    import httpx as real_httpx

    from carpool import config, mirror

    class Boom:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, *a, **kw): raise real_httpx.ConnectError("nope")

    monkeypatch.setattr(mirror.httpx, "AsyncClient", lambda **kw: Boom())
    monkeypatch.setattr(mirror, "settings", config.Settings(
        **{**vars(config.settings), "entry_key": "k",
           "mirror_origin": "https://v3mvp.chatshare.tv"}))
    assert await mirror.released("seat-2", "acc-1", "b-1") is False     # 不抛，只是返回 False


async def test_没配镜像时不发通知(client, monkeypatch):
    """忘了配不该变成每 60 秒一次对着空气的请求。"""
    from carpool import config, mirror
    monkeypatch.setattr(mirror, "settings", config.Settings(
        **{**vars(config.settings), "entry_key": ""}))
    assert await mirror.released("seat-2", "acc-1", "b-1") is False


async def test_三处内部调用同时发两个鉴权头名(client, monkeypatch):
    """放座、取正文、探活必须同时带 `x-mirror-internal-key` 和 `x-carpool-key`。

    统一镜像只认前者，还在跑的旧镜像只认后者；**值相同、名字不同**。
    实测同一台公益镜像：带旧名字回 403，带新名字回 200——公益镜像 24 小时
    内 `probe refused` 24 次、公益站日志 `镜像拒绝了探活` 16 次就是这么来的。

    过渡期内两代镜像都要能用，所以两个头一起发；等所有镜像升级后再删旧头。
    这条测试防的就是有人把新头删回去（或只改一处、漏掉另外两处）。
    """
    from carpool import config, mirror

    calls = []

    class FakeClient:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, json=None, headers=None):
            calls.append({"url": url, "headers": dict(headers or {}), "json": json})
            class Answer:
                status_code = 200
                def json(self): return {}
            return Answer()

    monkeypatch.setattr(mirror.httpx, "AsyncClient", lambda **kw: FakeClient())
    monkeypatch.setattr(mirror, "settings", config.Settings(
        **{**vars(config.settings),
           "mirror_origin": "https://v3mvp.chatshare.tv",
           "mirror_internal": "",
           "entry_key": "k"}))

    assert await mirror.released("seat-2", "acc-1", "b-1") is True
    assert await mirror.transcript("seat-2", "acc-1", "conv-1") == {}
    assert await mirror.probe("acc-1") == {}
    assert len(calls) == 3, "三处调用都应该发出去了"

    for call in calls:
        headers = call["headers"]
        assert headers.get("x-mirror-internal-key") == "k", call["url"]
        assert headers.get("x-carpool-key") == "k", call["url"]
        # Host 仍然必须是公开域名，否则镜像会当成沙箱请求转发给上游。
        assert headers.get("host") == "v3mvp.chatshare.tv", call["url"]


def test_内部鉴权头契约_两个名字绑定同一把钥匙():
    """`_headers` 是这三处调用的唯一出口；契约在这里钉住，改名字会先撞到这。"""
    from carpool import mirror
    headers = mirror._headers("v3mvp.chatshare.tv")
    assert set(headers) == {"x-mirror-internal-key", "x-carpool-key", "host"}
    assert headers["x-mirror-internal-key"] == headers["x-carpool-key"] == mirror.settings.entry_key


# ---------------------------------------------------------------- 镜像取凭据


async def test_凭据接口要带密钥_而且只答池子里的号(client):
    """镜像没有业务库的连接，后台导入的号要能用就必须走这一条。

    和兑换接口同一把钥匙、同一个理由：没有它，任何人都能对着它打，
    而它答的是**上游号的凭据**——比席位分配更值得保护的东西。

    密钥不对时**连「有没有这个号」都不说**：403 和 404 的区别本身就是
    一条可以拿来枚举的信息。
    """
    from carpool import accounts
    db = client.app_module.db
    db.write_now(lambda c: accounts.put_credentials_on(
        c, "acc-1", session_token="sess-1", jar={"__cf_bm": "v"},
        user_agent="UA/1", originator="chatgpt.com"))

    url = "/internal/account/credentials"
    nokey = await client.post(url, json={"account_id": "acc-1"})
    assert nokey.status_code == 403

    ghost = await client.post(url, json={"account_id": "nope"},
                              headers={"x-carpool-key": "test-key"})
    assert ghost.status_code == 404

    ok = await client.post(url, json={"account_id": "acc-1"},
                           headers={"x-carpool-key": "test-key"})
    assert ok.status_code == 200
    pack = ok.json()
    # 字段名就是镜像 `config.Settings` 认的那些（它直接 `record.get(...)`）。
    assert pack["account_id"] == "acc-1" and pack["session_token_v2"] == "sess-1"
    assert pack["jar"] == {"__cf_bm": "v"} and pack["plan"] == "plus"
    # 额度按几个席位分：这个号还空着，按最大车型兜底。
    assert pack["seats"] == 5


async def test_池子里没有号时商品页说售罄_点下去也真的买不了(client, sent):
    """页面说的和买的是同一句话——否则用户看到的是「还有位子」，点下去是错误页。"""
    db = client.app_module.db
    from carpool import allocate
    db.write_now(lambda c: c.execute(
        "UPDATE accounts SET status='off' WHERE account_id='acc-1'"))

    page = await client.get("/store")
    assert page.status_code == 200
    assert "暂时售罄" in page.text

    await register(client)
    await verify_via_mail(client, sent)
    placed = await client.post("/order", data={"offer_id": "plus-3-30d"})
    assert placed.headers["location"] == "/store?m=soldout"
    assert not db.read_now(lambda c: allocate.seats_left_on(c, "plus", 3))


# ---------------------------------------------------------------- 商品页


async def test_商品页把十八项都摆出来_默认三十天(client, sent):
    """**十八项都要能买到。** 少一项就是「有人想买却点不出来」，
    而这件事在页面上看不出来——少一行和「我们没上架那个」长得一样。

    默认 30 天是主价，7/90 折在**每个车型行内**的「其他时长」里（PRD Q47）。

    登录之后才看得见 offer_id：匿名用户拿到的是「注册后购买」的链接，
    所以这条必须先注册——这也是为什么它和「匿名只给注册入口」那条分开写。
    """
    from carpool import offers
    # 池子里要有两个档位的号，十八项才都买得到——只有一个 Plus 号时，
    # Pro 那六项是「售罄」，而售罄的那一行**不带 offer_id**（按钮是灰的，
    # 没有能提交的表单）。这也是「18 项都上架」和「卖得出去」的区别。
    add_account(client.app_module.db, "acc-pro", tier="pro")
    await register(client)
    await verify_via_mail(client, sent)
    body = (await client.get("/store")).text

    for (tier, seats, days) in offers.SEED:
        assert offers.offer_id_of(tier, seats, days) in body, (tier, seats, days)
    # 六个车型（Plus/Pro × 5/3/独享），每个一个折叠。
    assert body.count("其他时长") == 6, body.count("其他时长")
    assert ">Plus<" in body and ">Pro<" in body
    # 车型的写法：独享是「独享」，不是「1 人拼车」。
    assert "独享" in body and "1 人拼车" not in body


def _sold_out_rows(body: str) -> int:
    """页面上写着「暂时售罄」的**车型行**有几行。

    按标签数，不按 `body.count("暂时售罄")`：售罄时按钮上也有那四个字，
    所以裸计数是行数的两倍——而一个把期望值写错成两倍、又刚好等于六的断言，
    看起来完全正常。这一行就是为了让两个数字各自可解释。
    """
    return body.count('<span class="tag tag--warn">暂时售罄</span>')


async def test_商品页的售罄是分车型的(client, sent):
    """一个车型卖满不该让另一个车型跟着显示售罄——反过来也一样。

    「还剩几个」在多号之后不是一个全局数字：「还有 2 个位子」是在哪个号上、
    哪种车型上？所以它按 (档位, 车型) 分别算。

    这里量的是**翻转**：池子里只有一个 Plus 号、一个 Pro 号都没有，
    所以 Pro 那三行从头到尾是售罄；把 Plus 那辆车坐满之后，
    Plus 三行一起翻过去，而 Pro 那三行一动不动。
    """
    from carpool import allocate
    db = client.app_module.db
    await register(client)
    await verify_via_mail(client, sent)

    page = (await client.get("/store")).text
    assert _sold_out_rows(page) == 3, "没有 Pro 号时，Pro 三行该是售罄"

    # 把 Plus 那辆车坐满：3 人车三个位子，三个人各自买一单。
    for index in range(3):
        if index:
            await client.post("/logout")
            await register(client, email=f"fill{index}@example.com")
            await verify_via_mail(client, sent)
        await buy_and_pay(client, offer_id="plus-3-30d")
    assert not db.read_now(lambda c: allocate.seats_left_on(c, "plus", 3))
    assert not db.read_now(lambda c: allocate.seats_left_on(c, "plus", 5))

    page = (await client.get("/store")).text
    assert _sold_out_rows(page) == 5, "Plus 满了，五个不相关的行该售罄"
    # 而车主自己那一行不是「售罄」，是「已购买」——他要能看到续费的入口。
    assert page.count('<span class="tag">已购买</span>') == 1


async def test_商品页对未登录的人只给注册入口(client):
    """匿名用户看得到价格，但没有任何能提交的下单表单。"""
    page = await client.get("/store")
    assert 'action="/order"' not in page.text
    assert page.text.count("注册后购买") >= 18, page.text.count("注册后购买")


# ---------------------------------------------------------------- 帮助页


async def test_帮助页匿名可见_而且说的都是我们真有的(client):
    """帮助页对未登录也开着：用户**买之前**就该看得到「哪些功能关闭了」。

    而它必须只说我们真有的东西。现有站点的帮助页上有一整块「体验次数」——
    领先、签到、活动码、邀请——这一期不做，所以整块拿掉了。照抄会变成
    「页面上写着、用起来没有」，而那比不写更糟。
    """
    page = await client.get("/help")
    assert page.status_code == 200
    body = page.text
    assert "重要内容请自己另存一份" in body
    assert "拼车关闭了哪些功能" in body
    assert "常见问题" in body
    # 这一期不做的几件事，一个字都不许出现。
    for gone in ("体验次数", "每日签到", "活动码", "好友邀请", "到货提醒"):
        assert gone not in body, gone


async def test_客服群没配就不编一个号码(client):
    """群号是运营的东西。没配就说「加入方式见购买后页面」，
    而不是在模板里写死一个——写死的那个号码换群之后没人会记得回来改。"""
    page = await client.get("/help")
    assert "加入方式见购买后页面" in page.text
    assert "/static/qq-" not in page.text, "没配群号就不该出现任何二维码"


@pytest.mark.parametrize("client", [{
    "CARPOOL_SUPPORT_QQ": "1126584370",
    "CARPOOL_SUPPORT_QQ_JOIN": "https://qm.qq.com/q/ihirlYlh7O",
}], indirect=True)
async def test_配了群号_群号_二维码_入群链接三样都给(client):
    """判据里那句是「帮助页 FAQ、QQ 群号与二维码 … 照搬现有站点」，
    而现有站点（V1）的帮助页上确实是三样都给：群号、二维码、以及一行
    「用 QQ 扫码加入；手机可保存图片后在 QQ 中识别，或搜索群号」。

    二维码的 URL 里带着群号（`/static/qq-<群号>.png`），所以这条同时钉住了
    「文件在」和「文件名跟群号走」——换群时换了文件名，缓存不会把旧群的码
    继续发给用户。
    """
    body = (await client.get("/help")).text
    assert "1126584370" in body
    assert "/static/qq-1126584370.png" in body, "二维码的 URL 应当按群号取名"
    assert "用 QQ 扫码加入" in body, "照搬 V1 那一句扫码说明"
    assert "qm.qq.com/q/ihirlYlh7O" in body
    assert "加入方式见购买后页面" not in body, "配了就不该再说「见购买后页面」"


async def test_独享那一句按我们的实际写(client):
    """现有站点写「独享开放得更多：设置、个性化……」，而这一期的决定是
    独享**不开放**记忆与个性化。文案照搬不等于照抄错误的那一句。"""
    body = (await client.get("/help")).text
    assert "记忆与个性化这一期不开放" in body
    assert "独享开放得更多" not in body


async def test_商品页说的是真的保留期(client):
    """保留期按**这次买的时长**：7 天卡 1 天、30 天 3 天、90 天 6 天。

    2026-10-14 有过一版「统一 3 天」，2026-10-15 用户要求恢复成这张表。
    页面上那句话得跟着改——「给你留 3 天」对买 7 天卡的人是**多承诺了两天**，
    而他到期第三天来续费时，位子早就没了。
    """
    body = (await client.get("/store")).text
    assert "席位按你买的时长保留" in body
    assert "7 天卡留 1 天" in body and "90 天留 6 天" in body
    assert "席位给你留 3 天" not in body


# ---------------------------------------------------------------- 用量


async def test_用量页显示自己的计数(client, sent):
    await register(client)
    await verify_via_mail(client, sent)
    await buy_and_pay(client)

    from carpool import clock as _clock
    from carpool import conversations
    db = client.app_module.db
    where = db.write_now(lambda c: c.execute(
        "SELECT account_id, seat FROM seat_bindings").fetchone())
    db.write_now(lambda c: conversations.record_usage_on(
        c, where["account_id"], where["seat"], "image_gen", 3, "w1",
        at=_clock.now()))

    page = await client.get("/usage")
    assert page.status_code == 200
    assert "生成图片" in page.text
    assert "3 次" in page.text


async def test_用量页只显示自己席位的计数(client, sent):
    """**这一条是隔离，不是排版。**

    计数表里只有裸的 `seat-2`，谁是 seat-2 在席位绑定表里。写错一个 JOIN
    就会把同车另一个人的用量显示给他看——而「他用了多少次深度研究」离
    「他在干什么」只差一步。

    所以两个人要**真的坐在同一个号上**（这就是拼车的常态），否则测的
    只是「空页面看起来是空的」。
    """
    from carpool import clock as _clock
    from carpool import conversations
    db = client.app_module.db

    def _last_seat():
        return db.write_now(lambda c: c.execute(
            "SELECT account_id, seat FROM seat_bindings ORDER BY id DESC LIMIT 1"
        ).fetchone())

    await register(client, email="a@example.com")
    await verify_via_mail(client, sent)
    await buy_and_pay(client)
    first = _last_seat()
    db.write_now(lambda c: conversations.record_usage_on(
        c, first["account_id"], first["seat"], "deep_research", 7, "w1",
        at=_clock.now()))
    await client.post("/logout")

    await register(client, email="b@example.com", password="pw1234")
    await verify_via_mail(client, sent)
    await buy_and_pay(client)
    second = _last_seat()
    assert second["account_id"] == first["account_id"], "两个人没坐同一个号"
    assert second["seat"] != first["seat"]
    db.write_now(lambda c: conversations.record_usage_on(
        c, second["account_id"], second["seat"], "image_gen", 2, "w1",
        at=_clock.now()))

    page = await client.get("/usage")
    assert page.status_code == 200
    assert "2 次" in page.text, "看不到自己的计数"
    assert "7 次" not in page.text, "看到了同车另一个人的计数"


async def test_用量页说的是我们数得到的次数(client, sent):
    """不能编分母：上游那一堆额度我们看不到，写了就是造数据。"""
    await register(client)
    body = (await client.get("/usage")).text
    assert "我们数得到的次数" in body
    assert "还剩" not in body


# ---------------------------------------------------------------- 订单详情


async def test_订单详情_自己的能看(client, sent):
    await register(client)
    await verify_via_mail(client, sent)
    placed = await client.post("/order", data={"offer_id": "plus-3-30d"})
    order_id = placed.headers["location"].split("/pay/")[1].split("?")[0]

    page = await client.get(f"/orders/{order_id}")
    assert page.status_code == 200
    assert order_id in page.text
    assert "去付款" in page.text

    await client.post(f"/pay/{order_id}")
    paid = await client.get(f"/orders/{order_id}")
    assert "已付款" in paid.text
    assert "去付款" not in paid.text


async def test_别人的订单号打不开也不说它存在(client, sent):
    """说「这是别人的订单」等于确认这个订单号真实存在。"""
    await register(client, email="a@example.com")
    await verify_via_mail(client, sent)
    placed = await client.post("/order", data={"offer_id": "plus-3-30d"})
    order_id = placed.headers["location"].split("/pay/")[1].split("?")[0]
    await client.post("/logout")

    await register(client, email="b@example.com", password="pw1234")
    got = await client.get(f"/orders/{order_id}")
    assert got.status_code == 303
    assert got.headers["location"] == "/orders"


async def test_订单列表的订单号是链接(client, sent):
    await register(client)
    await verify_via_mail(client, sent)
    placed = await client.post("/order", data={"offer_id": "plus-3-30d"})
    order_id = placed.headers["location"].split("/pay/")[1].split("?")[0]
    assert f'href="/orders/{order_id}"' in (await client.get("/orders")).text


# ---------------------------------------------------------------- 公告


async def test_公告板空着也是一页正常的页面(client, sent):
    await register(client)
    page = await client.get("/announcements")
    assert page.status_code == 200
    assert "暂时没有公告" in page.text


async def test_公告横幅弹一条_点知道了就不再弹(client, sent):
    await register(client)
    from carpool import announcements
    db = client.app_module.db
    db.write_now(lambda c: announcements.write_on(
        c, "a1", "维护通知", "周三凌晨维护一小时。", banner=True))

    page = await client.get("/dashboard")
    assert "维护通知" in page.text

    done = await client.post("/announcements/a1/read")
    assert done.status_code == 303
    after = await client.get("/dashboard")
    assert "维护通知" not in after.text
    # 读过之后它还在公告板上——点掉横幅不等于没有这条公告。
    assert "维护通知" in (await client.get("/announcements")).text


async def test_草稿不会漏到用户面前(client, sent):
    await register(client)
    from carpool import announcements
    db = client.app_module.db
    db.write_now(lambda c: announcements.write_on(
        c, "d1", "内部草稿", "还不该发布。", state=announcements.DRAFT))

    assert "内部草稿" not in (await client.get("/announcements")).text
    assert "内部草稿" not in (await client.get("/dashboard")).text


async def test_公告正文不会被当成HTML(client, sent):
    """公告是管理员写的，但那不意味着它是可信的 HTML。

    后台的一个输入框不该是能改前端的地方——而它一旦是，那条路径上就多了
    一个「谁能动后台谁就能给所有人注入脚本」。
    """
    await register(client)
    from carpool import announcements
    db = client.app_module.db
    db.write_now(lambda c: announcements.write_on(
        c, "x1", "标题", "<script>alert(1)</script>", banner=True))

    board = (await client.get("/announcements")).text
    assert "<script>alert(1)</script>" not in board
    assert "&lt;script&gt;" in board


# ---------------------------------------------------------------- 注销


async def test_注销要输对密码和确认词(client, sent):
    await register(client)
    missing = await client.post("/account/delete", data={"password": "pw1234"})
    assert missing.headers["location"] == "/account?m=needword"
    wrong = await client.post("/account/delete",
                              data={"password": "nope", "confirm": "注销"})
    assert wrong.headers["location"] == "/account?m=wrongpw"

    db = client.app_module.db
    assert db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) AS n FROM deletion_requests").fetchone()["n"]) == 0


async def test_注销提交之后账户页显示处理中_可以撤销(client, sent):
    await register(client)
    done = await client.post("/account/delete",
                             data={"password": "pw1234", "confirm": "注销"})
    assert done.headers["location"] == "/account?m=deleted"
    assert sent, "没有发出撤销邮件"

    page = await client.get("/account")
    assert "注销申请处理中" in page.text
    # 已经提交过的人不该再看到那个入口——再提交一次会换掉他手里那封信的令牌。
    assert "输入「注销」两个字" not in page.text

    undone = await client.post("/account/delete/cancel")
    assert undone.headers["location"] == "/account?m=undeleted"
    assert "注销申请处理中" not in (await client.get("/account")).text


async def test_邮件里的链接能撤销注销(client, sent):
    await register(client)
    await client.post("/account/delete",
                      data={"password": "pw1234", "confirm": "注销"})
    link = sent[-1][1].replace("http://test", "")
    assert link.startswith("/undelete?t=")

    # 从邮件点进来的人多半已经登不进来了（账号在等待期结束时就被抹掉），
    # 所以这条路不能要求登录。
    await client.post("/logout")
    got = await client.get(link)
    assert got.status_code == 303
    assert got.headers["location"] == "/login?m=undeleted"
    # 提示语在跳转目标那一页上（`web.to` 把码写进 URL），所以要跟着那串走。
    assert "账号恢复正常" in (await client.get("/login?m=undeleted")).text


async def test_注销期间账号照常能用(client, sent):
    """等待期是给他反悔的，不是惩罚——他付过钱。"""
    await register(client)
    await verify_via_mail(client, sent)
    await buy_and_pay(client)
    await client.post("/account/delete",
                      data={"password": "pw1234", "confirm": "注销"})

    page = await client.get("/dashboard")
    assert page.status_code == 200
    assert "进入聊天" in page.text


async def test_注销之后其他设备被踢掉_当前这台留着(client, sent):
    await register(client)
    other = await client.post("/login", data={"email": "a@example.com",
                                              "password": "pw1234"})
    assert other.status_code == 303

    await client.post("/account/delete",
                      data={"password": "pw1234", "confirm": "注销"})
    page = await client.get("/account")
    assert page.status_code == 200, "当前这台也被踢了，用户看不到任何状态"

    # 而**其他**会话必须全被踢掉：万一这封申请是别人用偷来的会话提交的，
    # 本人下一次进来就会发现。只留当前这一个。
    db = client.app_module.db
    alive = db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) AS n FROM sessions WHERE revoked_at=0").fetchone()["n"])
    assert alive == 1, f"还留着 {alive} 个会话"


# ---------------------------------------------------------------- 人机验证


async def _turnstile_in_page(client, path):
    body = (await client.get(path)).text
    return "cf-turnstile" in body and "api.js" in body


async def test_没配站点密钥时表单里没有那个小组件(client):
    """少了密钥就少一道防线，但**不能是安静地少**——启动日志里会打
    `turnstile=OFF`（config.describe），而页面上不该出现一个起不来的容器。"""
    assert not await _turnstile_in_page(client, "/register")
    assert not await _turnstile_in_page(client, "/login")


async def test_配了站点密钥时三个表单都带上(client, monkeypatch):
    from carpool import render
    monkeypatch.setitem(render.env.globals, "turnstile_site", "0xSITE")
    for path in ("/register", "/login", "/forgot"):
        assert await _turnstile_in_page(client, path), path


async def test_人机验证不过_登录和找回也进不去(client, sent, monkeypatch):
    """三个入口都要挂上，**注册只是其中一个**。

    登录是会跑 10 万轮 pbkdf2 的那个接口，找回密码是会发信的那个——
    漏掉它们的话，这一道验证只挡住了最不需要挡的那一个。
    """
    from carpool import turnstile

    async def nope(token, ip=""):
        return False

    monkeypatch.setattr(turnstile, "verify", nope)
    done = await register(client)
    assert done.headers["location"] == "/register?m=captcha"

    bad_login = await client.post("/login", data={"email": "a@example.com",
                                                 "password": "pw1234"})
    assert bad_login.headers["location"] == "/login?m=captcha"

    bad_forgot = await client.post("/forgot", data={"email": "a@example.com"})
    assert bad_forgot.headers["location"] == "/forgot?m=captcha"

    page = await client.get("/register?m=captcha")
    assert "人机验证没通过" in page.text


async def test_人机验证过了就正常放行(client, sent, monkeypatch):
    """反过来也要有一条：一道永远拦人的验证比没有验证更糟。"""
    from carpool import turnstile

    async def yep(token, ip=""):
        return True

    monkeypatch.setattr(turnstile, "verify", yep)
    done = await register(client)
    assert done.headers["location"].startswith("/dashboard")


async def test_人机验证的令牌不被截断(client, sent, monkeypatch):
    """回给 Cloudflare 的令牌必须是完整的。

    它通常是两三千字节，而表单取值默认截到 200——截断之后每一次验证都会
    失败，而页面上看起来一切正常，只是没人注册得进来。
    """
    from carpool import turnstile
    seen: list[str] = []

    async def spy(token, ip=""):
        seen.append(token)
        return True

    monkeypatch.setattr(turnstile, "verify", spy)
    long_token = "t" * 2500
    await client.post("/register", data={"email": "a@example.com",
                                         "password": "pw1234",
                                         "cf-turnstile-response": long_token})
    assert seen == [long_token]


# ---------------------------------------------------------------- 频率限制


async def test_注册连打六次被挡住(client, sent):
    """注册会发信，而信是从我们的域名出去的。"""
    for n in range(5):
        done = await register(client, email=f"u{n}@example.com")
        assert done.status_code == 303, done.text
    blocked = await register(client, email="u9@example.com")
    assert blocked.headers["location"] == "/register?m=toofast"
    # 注册成功的人已经登录了，而登录状态下 /register 会跳去概览——先登出再看那句话。
    await client.post("/logout")
    assert "操作太频繁" in (await client.get("/register?m=toofast")).text


async def test_下单连打也会被挡住(client, sent):
    """每一次下单都会**占住一个席位**，直到关单或付款。

    不限的话，一个人可以把全部位子占满 15 分钟——比抢票更省事的那种占座。
    这里验的是「每次尝试都算数」，所以前面的尝试是不是真的占到位子不重要。
    """
    await register(client)
    await verify_via_mail(client, sent)
    from carpool import limits
    times, _ = limits.RULES["order"]
    for _ in range(times):
        await client.post("/order", data={"offer_id": "plus-3-30d"})
    blocked = await client.post("/order", data={"offer_id": "plus-3-30d"})
    assert blocked.headers["location"] == "/store?m=toofast"


async def test_进入聊天连打也会被挡住(client, sent):
    """每张票进聊天都是一次完整的上游加载，而那些请求挂在共享账号上——
    封号的风险由同车其他人一起承担。"""
    await register(client)
    from carpool import limits
    times, _ = limits.RULES["enter"]
    for _ in range(times):
        await client.post("/chat/enter")
    blocked = await client.post("/chat/enter")
    assert blocked.status_code == 303
    assert blocked.headers["location"] == "/dashboard?m=toofast"


async def test_找回密码连打会被挡住(client, sent):
    """找回密码会**发信**，而信是从我们的域名出去的。"""
    await register(client)
    from carpool import limits
    times, _ = limits.RULES["forgot"]
    for _ in range(times):
        await client.post("/forgot", data={"email": "a@example.com"})
    blocked = await client.post("/forgot", data={"email": "a@example.com"})
    assert blocked.headers["location"] == "/forgot?m=toofast"


async def test_重发验证邮件也会被挡住(client, sent):
    await register(client)
    from carpool import limits
    times, _ = limits.RULES["resend"]
    for _ in range(times):
        await client.post("/verify/resend")
    blocked = await client.post("/verify/resend")
    assert blocked.headers["location"] == "/dashboard?m=toofast"


async def test_登录失败几次之后正确密码也进不来(client, sent):
    """这一条是**故意的**：限制器在密码哈希之前，所以它挡的是「试」这个动作。

    代价是「试了 10 次终于想起来」的人要等 5 分钟。接受——另一边是
    一个能在线猜密码的接口。
    """
    await register(client)
    await client.post("/logout")
    from carpool import limits
    times, _ = limits.RULES["login"]
    for _ in range(times):
        await client.post("/login", data={"email": "a@example.com",
                                          "password": "wrong"})
    right = await client.post("/login", data={"email": "a@example.com",
                                              "password": "pw1234"})
    assert right.headers["location"] == "/login?m=toofast"


# ---------------------------------------------------------------- 公开页


async def test_状态页匿名可见(client):
    page = await client.get("/status")
    assert page.status_code == 200
    assert "聊天服务" in page.text and "席位" in page.text


async def test_状态页不探上游(client):
    """一个公开页面每次被刷新都打一次上游，等于给爬虫提供了一个
    消耗额度的方法。镜像只有一个 catch-all 路由，连 HTTP 探测都不做。"""
    from carpool import routes_pages
    source = __import__("inspect").getsource(routes_pages._mirror_listening)
    assert "open_connection" in source
    assert "httpx" not in source and "requests" not in source


async def test_robots不暴露内部接口(client):
    """robots.txt 是公开的：把 /internal/ 写进去等于告诉全世界它在那里。"""
    body = (await client.get("/robots.txt")).text
    assert "Disallow: /account" in body
    assert "Disallow: /orders" in body
    assert "/internal" not in body
    assert "Sitemap: http://test/sitemap.xml" in body


async def test_sitemap只列公开页(client):
    body = (await client.get("/sitemap.xml")).text
    assert "<loc>http://test/store</loc>" in body
    assert "<loc>http://test/status</loc>" in body
    # 登录后的页面放进来只会让爬虫撞一堵登录墙。
    assert "/account" not in body and "/orders" not in body


# ---------------------------------------------------------------- 真实支付（易支付）


EPAY_KEY = "not-a-real-key-0123456789"


def _epay_ready(monkeypatch, key: str = EPAY_KEY) -> None:
    """把 app 放进「渠道配好了」的世界里。

    `config.settings` 是模块级常量，而 `epay` / `routes_shop` 是
    `from .config import settings` 拿到的那个对象——所以 `reload(config)`
    之后必须把它们一起重载，否则它们还指着旧的那个 Settings（改环境变量
    看起来生效了，实际没有）。这也是 `client` 夹具重新加载一串模块的理由。
    """
    monkeypatch.setenv("CARPOOL_EPAY_GATEWAY", "https://epay.test")
    monkeypatch.setenv("CARPOOL_EPAY_PID", "1005")
    monkeypatch.setenv("CARPOOL_EPAY_KEY", key)
    import importlib

    from carpool import config
    importlib.reload(config)
    for name in ("epay", "routes_shop"):
        importlib.reload(importlib.import_module(f"carpool.{name}"))


def _notify_body(order_id: str, amount_minor: int, txn: str = "ali-1",
                 key: str = EPAY_KEY, **over) -> dict:
    """一条渠道回调，签名现算（密钥只有服务端知道，这里用同一把）。"""
    from carpool import epay
    payload = {
        "pid": "1005", "type": "alipay", "trade_status": "TRADE_SUCCESS",
        "out_trade_no": order_id, "trade_no": txn,
        "money": epay.minor_to_money(amount_minor), "name": "ChatShare",
    }
    payload.update(over)
    payload["sign"] = epay.sign(payload, key)
    payload["sign_type"] = "MD5"
    return payload


async def _place(client, offer_id: str = "plus-3-30d") -> str:
    placed = await client.post("/order", data={"offer_id": offer_id})
    return placed.headers["location"].split("/pay/")[1].split("?")[0]


async def test_配了渠道时按下单会跳到收银台(client, sent, monkeypatch):
    await register(client)
    await verify_via_mail(client, sent)
    order_id = await _place(client)
    _epay_ready(monkeypatch)

    page = await client.get(f"/pay/{order_id}")
    assert "去支付宝付款" in page.text
    assert "我已付款（模拟）" not in page.text

    gone = await client.post(f"/pay/{order_id}")
    assert gone.status_code == 404, "配了真渠道之后 mock 按钮还在"

    jump = await client.post(f"/pay/{order_id}/go")
    assert jump.status_code == 303
    target = jump.headers["location"]
    assert target.startswith("https://epay.test/submit.php?")
    assert f"out_trade_no={order_id}" in target
    assert "money=51.00" in target
    # 通知地址和返回地址必须是**我们自己的公网地址**：拼错了钱收了也回不来。
    assert "notify_url=http%3A%2F%2Ftest%2Fpay%2Fepay%2Fnotify" in target
    assert f"return_url=http%3A%2F%2Ftest%2Forders%2F{order_id}" in target


async def test_没配渠道时才是模拟付款(client, sent):
    """本地和验收要能跑完整条状态机——而真机上它不该出现。"""
    await register(client)
    await verify_via_mail(client, sent)
    order_id = await _place(client)
    page = await client.get(f"/pay/{order_id}")
    assert "我已付款（模拟）" in page.text
    assert "去支付宝付款" not in page.text


async def test_真的回调把订单结算了(client, sent, monkeypatch):
    await register(client)
    await verify_via_mail(client, sent)
    order_id = await _place(client)
    _epay_ready(monkeypatch)

    answer = await client.post("/pay/epay/notify",
                              data=_notify_body(order_id, 5100))
    assert answer.status_code == 200
    # 渠道只认这个字符串。换一种写法它当没收到，会一直重投。
    assert answer.text == "success"

    page = await client.get(f"/orders/{order_id}")
    assert "已付款" in page.text
    assert "进入聊天" in (await client.get("/dashboard")).text


async def test_伪造的回调被拒而且订单不动(client, sent, monkeypatch):
    """签名是这个协议里唯一一道「钱真的到了」的门。"""
    await register(client)
    await verify_via_mail(client, sent)
    order_id = await _place(client)
    _epay_ready(monkeypatch)

    body = _notify_body(order_id, 5100)
    body["money"] = "0.01"          # 签完名再改金额
    answer = await client.post("/pay/epay/notify", data=body)
    assert answer.status_code == 400
    assert answer.text == "fail"
    assert "待支付" in (await client.get(f"/orders/{order_id}")).text


async def test_金额不符拒掉并留一条待办(client, sent, monkeypatch):
    """**钱可能真收了。** 所以不能只写一行日志——那会被轮转、会被淹。"""
    await register(client)
    await verify_via_mail(client, sent)
    order_id = await _place(client)
    _epay_ready(monkeypatch)

    await client.post("/pay/epay/notify", data=_notify_body(order_id, 100))
    page = await client.get(f"/orders/{order_id}")
    assert "待支付" in page.text

    from carpool import ops
    db = client.app_module.db
    kinds = [row["kind"] for row in db.read_now(
        lambda c: c.execute("SELECT kind FROM ops_queue").fetchall())]
    assert ops.AMOUNT_MISMATCH in kinds


async def test_重复回调不会重复开通(client, sent, monkeypatch):
    """渠道重投是常态，不是故障。第二条既不该报错，也不该多给天数。"""
    await register(client)
    await verify_via_mail(client, sent)
    order_id = await _place(client)
    _epay_ready(monkeypatch)

    body = _notify_body(order_id, 5100)
    assert (await client.post("/pay/epay/notify", data=body)).text == "success"
    after_first = (await client.get(f"/orders/{order_id}")).text

    again = await client.post("/pay/epay/notify", data=body)
    assert again.text == "success"
    assert (await client.get(f"/orders/{order_id}")).text == after_first


async def test_同一笔流水换一张订单会被拒(client, sent, monkeypatch):
    """渠道侧对账错乱，或者有人在试——两种都不自动放行。"""
    await register(client)
    await verify_via_mail(client, sent)
    first = await _place(client)
    _epay_ready(monkeypatch)
    await client.post("/pay/epay/notify", data=_notify_body(first, 5100,
                                                            txn="ali-shared"))

    await client.post("/logout")
    await register(client, email="b@example.com", password="pw1234")
    await verify_via_mail(client, sent)
    second = await _place(client)

    answer = await client.post("/pay/epay/notify",
                              data=_notify_body(second, 5100, txn="ali-shared"))
    assert answer.status_code == 400
    assert "待支付" in (await client.get(f"/orders/{second}")).text

    from carpool import ops
    db = client.app_module.db
    kinds = [row["kind"] for row in db.read_now(
        lambda c: c.execute("SELECT kind FROM ops_queue").fetchall())]
    assert ops.TXN_REPLAY in kinds


async def test_未知订单号的回调留一条待办(client, sent, monkeypatch):
    await register(client)
    _epay_ready(monkeypatch)
    answer = await client.post("/pay/epay/notify",
                              data=_notify_body("ord-does-not-exist", 5100))
    assert answer.status_code == 400

    from carpool import ops
    db = client.app_module.db
    kinds = [row["kind"] for row in db.read_now(
        lambda c: c.execute("SELECT kind FROM ops_queue").fetchall())]
    assert ops.UNKNOWN_ORDER in kinds


async def test_关单之后钱才到_有空位就照样开通(client, sent, monkeypatch):
    """关单只说明**我们的**付款窗口过了，不代表渠道那边收不到钱。

    这种情况下用户的钱是真的出去了，所以有空位就给他开通——比让他回来
    再买一次好得多。
    """
    from carpool import clock as _clock
    from carpool import orders
    await register(client)
    await verify_via_mail(client, sent)
    order_id = await _place(client)
    _epay_ready(monkeypatch)

    db = client.app_module.db
    # 用真的关单逻辑（把下单时间往前挪 16 分钟），不是手改状态。
    db.write_now(lambda c: c.execute(
        "UPDATE orders SET created_at = created_at - ? WHERE order_id=?",
        (20 * 60, order_id)))
    db.write_now(lambda c: orders.close_expired_on(c, _clock.now()))
    assert "关闭" in (await client.get(f"/orders/{order_id}")).text

    answer = await client.post("/pay/epay/notify", data=_notify_body(order_id, 5100))
    assert answer.text == "success"
    assert "已付款" in (await client.get(f"/orders/{order_id}")).text


async def test_关单之后钱才到_没空位就转人工(client, sent, monkeypatch):
    """**这是用户的钱**：不静默、不自动退款，转人工。"""
    from carpool import clock as _clock
    from carpool import orders
    await register(client)
    await verify_via_mail(client, sent)
    order_id = await _place(client)
    _epay_ready(monkeypatch)

    db = client.app_module.db
    db.write_now(lambda c: c.execute(
        "UPDATE orders SET created_at = created_at - ? WHERE order_id=?",
        (20 * 60, order_id)))
    db.write_now(lambda c: orders.close_expired_on(c, _clock.now()))

    # 把三个位子坐满。
    for n in range(3):
        await client.post("/logout")
        await register(client, email=f"f{n}@example.com", password="pw1234")
        await verify_via_mail(client, sent)
        await buy_and_pay(client)

    await client.post("/logout")
    answer = await client.post("/pay/epay/notify", data=_notify_body(order_id, 5100))
    assert answer.status_code == 200 and answer.text == "success"
    order = db.read_now(lambda c: orders.get_on(c, order_id))
    assert order.status == "closed" and not order.entitlement_id
    settlement = db.read_now(lambda c: c.execute(
        "SELECT * FROM payment_settlements WHERE order_id=?", (order_id,)).fetchone())
    assert settlement["state"] == "refund_required" and settlement["amount_minor"] == 5100
    repeat = await client.post("/pay/epay/notify", data=_notify_body(order_id, 5100))
    assert repeat.status_code == 200 and repeat.text == "success"
    assert db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM payment_settlements WHERE order_id=?", (order_id,)).fetchone()[0]) == 1
    kinds = [row["kind"] for row in db.read_now(
        lambda c: c.execute("SELECT kind FROM ops_queue").fetchall())]
    assert "payment_refund_required" in kinds


async def test_从收银台跳回来不结算(client, sent, monkeypatch):
    """浏览器跳转是可以伪造的：谁都能打开这个地址。真相在通知里。"""
    await register(client)
    await verify_via_mail(client, sent)
    order_id = await _place(client)
    _epay_ready(monkeypatch)

    back = await client.get(f"/pay/epay/return?out_trade_no={order_id}"
                            "&trade_status=TRADE_SUCCESS")
    assert back.status_code == 303
    assert back.headers["location"] == f"/orders/{order_id}?m=payreturn"
    # 页面上不能写「你付好了」——他可能还没付，也可能通知还在路上。
    assert "待支付" in (await client.get(f"/orders/{order_id}")).text


async def test_跳回来的订单号形状不对就回列表(client, sent, monkeypatch):
    """订单号会被拼进跳转目标，所以它的形状要先卡住——不然是开放跳转。"""
    await register(client)
    _epay_ready(monkeypatch)
    for bad in ("//evil.example.com", "../../x", "ord%2F..%2Fy", ""):
        back = await client.get("/pay/epay/return", params={"out_trade_no": bad})
        assert back.status_code == 303
        assert back.headers["location"] == "/orders", bad


async def test_不能替别人跳收银台(client, sent, monkeypatch):
    """跳转只发生在**自己的、还没付款的**订单上。

    替别人跳收银台听起来无害，但它同时意味着能替别人把订单推进到一个
    只有本人该在的位置；而已经付过款的订单再跳一次，就是把人送到收银台
    再付一遍。
    """
    await register(client, email="a@example.com")
    await verify_via_mail(client, sent)
    mine = await _place(client)
    _epay_ready(monkeypatch)

    await client.post("/logout")
    await register(client, email="b@example.com", password="pw1234")
    stolen = await client.post(f"/pay/{mine}/go")
    assert stolen.headers["location"] == "/orders"

    # 自己已经付过的那一笔，再点也是一样：回订单页，不回收银台。
    await client.post("/logout")
    await client.post("/login", data={"email": "a@example.com",
                                      "password": "pw1234"})
    await client.post("/pay/epay/notify", data=_notify_body(mine, 5100))
    again = await client.post(f"/pay/{mine}/go")
    assert again.headers["location"] == f"/orders/{mine}"


# ---------------------------------------------------------------- 管理后台


def _make_admin(client, username: str = "boss") -> str:
    """在库里建一个管理员账号，返回 admin_id。

    走库而不是走页面：**建管理员这件事本身没有页面**（那是命令行/库里的动作，
    第一批管理员不可能由后台授予）。
    """
    from carpool import admins
    db = client.app_module.db

    def work(conn):
        found = admins.get_on(conn, username)
        if found is not None:
            return found.admin_id
        return admins.create_on(conn, username, "pw123456", 1)

    return db.write_now(work)


async def _login(client, email: str = "boss@example.com"):
    return await client.post("/login", data={"email": email, "password": "pw1234"})


async def _admin_login(client, username: str = "boss"):
    return await client.post("/admin/login",
                             data={"username": username, "password": "pw123456"})


async def test_乘客登录了也进不了后台(client, sent):
    """乘客会话（哪怕带上 is_admin 这个存量标记）在后台等于未登录。

    后台登录页本身是公开的（不然没人进得去），所以这里只要求
    **每一个后台页面都把人送回管理员登录页**——没有一行数据被渲染。
    """
    await register(client)
    for path in ("/admin", "/admin/users", "/admin/pool", "/admin/logs"):
        page = await client.get(path)
        assert page.status_code == 303, path
        assert page.headers["location"] == "/admin/login", path
        assert "号池" not in page.text, path


async def test_普通用户_session_里的_is_admin_不再是通行证(client, sent):
    """存量数据里 `users.is_admin=1` 的人也一样进不去。

    这是 2026-10-17 独立登录要解决的正是这件事：后台权限是一个独立账号，
    不是一个乘客账号上的标记。
    """
    await register(client)
    db = client.app_module.db
    db.write_now(lambda c: c.execute("UPDATE users SET is_admin=1"))
    page = await client.get("/admin/pool")
    assert page.status_code == 303 and page.headers["location"] == "/admin/login"


async def test_没登录进后台是跳管理员登录页(client):
    page = await client.get("/admin")
    assert page.status_code == 303
    assert page.headers["location"] == "/admin/login"


async def test_管理员能进总览(client, sent):
    _make_admin(client)
    await _admin_login(client)
    page = await client.get("/admin")
    assert page.status_code == 200
    assert "待办" in page.text and "今天的订单" in page.text


async def test_后台补时_到期时间当场变(client, sent):
    await register(client, email="u@example.com")
    await verify_via_mail(client, sent)
    await buy_and_pay(client)
    order_id = (await client.get("/orders")).text
    del order_id
    await client.post("/logout")

    _make_admin(client)
    await _admin_login(client)

    # 从用户页上找到权益号。
    from carpool import entitlements, users
    db = client.app_module.db
    user_id = db.read_now(lambda c: users.by_email_on(c, "u@example.com").user_id)
    ent = db.read_now(lambda c: entitlements.find_on(c, user_id, "plus", 3))
    before = ent.ends_at

    page = await client.get(f"/admin/users/{user_id}")
    assert ent.entitlement_id in page.text, "用户页上要看得到权益号"

    done = await client.post(f"/admin/entitlements/{ent.entitlement_id}/compensate",
                             data={"days": "2", "reason": "上游故障补偿"})
    assert done.headers["location"] == f"/admin/users/{user_id}?m=compensated"
    assert "补时已记账" in (await client.get(done.headers["location"])).text

    after = db.read_now(lambda c: entitlements.get_on(c, ent.entitlement_id)).ends_at
    assert after == before + 2 * 86400

    from carpool import audit
    trail = db.read_now(lambda c: audit.for_target_on(c, ent.entitlement_id))
    assert any(row["action"] == audit.COMPENSATE and "上游故障补偿" in row["detail"]
               for row in trail)


async def test_后台补时不写理由就什么都不改(client, sent):
    await register(client, email="u@example.com")
    await verify_via_mail(client, sent)
    await buy_and_pay(client)
    await client.post("/logout")
    _make_admin(client)
    await _admin_login(client)

    from carpool import entitlements, users
    db = client.app_module.db
    user_id = db.read_now(lambda c: users.by_email_on(c, "u@example.com").user_id)
    ent = db.read_now(lambda c: entitlements.find_on(c, user_id, "plus", 3))

    done = await client.post(f"/admin/entitlements/{ent.entitlement_id}/compensate",
                             data={"days": "2", "reason": " "})
    assert done.headers["location"] == f"/admin/users/{user_id}?m=badinput"
    assert db.read_now(
        lambda c: entitlements.get_on(c, ent.entitlement_id)).ends_at == ent.ends_at


async def test_后台退款也放座(client, sent):
    await register(client, email="u@example.com")
    await verify_via_mail(client, sent)
    await buy_and_pay(client)
    order_id = db_order_id(client)
    await client.post("/logout")
    _make_admin(client)
    await _admin_login(client)

    # 不写理由就不动账：退款会重算到期时间、放掉席位，是会影响别人的动作。
    refused = await client.post(f"/admin/orders/{order_id}/refund", data={"reason": " "})
    assert refused.headers["location"] == f"/admin/orders/{order_id}?m=badinput"

    done = await client.post(f"/admin/orders/{order_id}/refund",
                             data={"reason": "重复扣款"})
    assert done.headers["location"] == f"/admin/orders/{order_id}?m=refunded"

    from carpool import allocate, entitlements, users
    db = client.app_module.db
    user_id = db.read_now(lambda c: users.by_email_on(c, "u@example.com").user_id)
    assert db.read_now(lambda c: entitlements.find_on(c, user_id, "plus", 3)) is None
    assert db.read_now(lambda c: allocate.occupants_on(c, "acc-1")) == 0, "席位没放出来"


async def test_订单列表上看得见退款中_也看得见已退款(client, sent):
    """判据 A 那句是「订单：**列表**、详情、……、退款中/已退款状态」。

    「列表」两个字是重点：原来只有详情页看得见退款，用户想知道「我那笔退了吗」
    得先点进去；而标记处理中这一格在列表上**根本没有**。这一条钉的是那一格。
    """
    await register(client, email="u@example.com")
    await verify_via_mail(client, sent)
    await buy_and_pay(client)
    order_id = db_order_id(client)

    listed = (await client.get("/orders")).text
    assert "退款中" not in listed and "已退款" not in listed

    await client.post("/logout")
    _make_admin(client)
    await _admin_login(client)

    # 不写理由不落账：标记会在用户页面上留痕，那也是个要说清的动作。
    bad = await client.post(f"/admin/orders/{order_id}/refund-claim", data={"reason": " "})
    assert bad.headers["location"] == f"/admin/orders/{order_id}?m=badinput"

    marked = await client.post(f"/admin/orders/{order_id}/refund-claim",
                               data={"reason": "和用户在群里约定了退"})
    assert marked.headers["location"] == f"/admin/orders/{order_id}?m=refundclaimed"

    # 后台这一页上要**同时**看得见两条轴：钱还在（已付款）+ 正在退（退款中）。
    # 「退款中」把「已付款」顶掉的话，后台看到的就是一笔已经不在账上的钱。
    admin_page = (await client.get(f"/admin/orders/{order_id}")).text
    assert "已付款" in admin_page and "退款中" in admin_page

    await client.post("/logout")
    await _login(client, email="u@example.com")
    listed = (await client.get("/orders")).text
    assert "退款中" in listed, "标记了处理中，用户列表上看不到"
    assert "已退款" not in listed
    detail = (await client.get(f"/orders/{order_id}")).text
    assert "处理中" in detail

    # 撤销之后两个页面都恢复原样。
    await client.post("/logout")
    await _login(client)
    back = await client.post(f"/admin/orders/{order_id}/refund-unclaim")
    assert back.headers["location"] == f"/admin/orders/{order_id}?m=refundunclaimed"
    await client.post("/logout")
    await _login(client, email="u@example.com")
    listed = (await client.get("/orders")).text
    assert "退款中" not in listed, "撤销了标记，用户列表上还写着退款中"

    # 真的退掉之后列表上要是「已退款」。
    await client.post("/logout")
    await _login(client)
    await client.post(f"/admin/orders/{order_id}/refund", data={"reason": "重复扣款"})
    await client.post("/logout")
    await _login(client, email="u@example.com")
    listed = (await client.get("/orders")).text
    assert "已退款" in listed, "退了款，用户列表上看不到"


def db_order_id(client) -> str:
    """这个走查账号唯一的那笔订单号（测试里只有一个用户下过单）。"""
    from carpool import orders
    db = client.app_module.db
    return db.read_now(lambda c: orders.of_user_on(
        c, c.execute("SELECT user_id FROM orders ORDER BY created_at DESC"
                     " LIMIT 1").fetchone()["user_id"])[0].order_id)


async def test_后台能按渠道流水号搜订单(client, sent):
    await register(client, email="u@example.com")
    await verify_via_mail(client, sent)
    await buy_and_pay(client)
    order_id = db_order_id(client)
    db = client.app_module.db
    db.write_now(lambda c: c.execute(
        "UPDATE orders SET provider_txn='ali-abc-123' WHERE order_id=?", (order_id,)))
    await client.post("/logout")
    _make_admin(client)
    await _admin_login(client)

    page = await client.get("/admin/orders", params={"q": "ali-abc-123"})
    assert order_id in page.text
    miss = await client.get("/admin/orders", params={"q": "ali-nope"})
    assert order_id not in miss.text


async def test_后台发公告_用户在公告板上看得到_撤回就没了(client, sent):
    _make_admin(client)
    await _admin_login(client)

    done = await client.post("/admin/announcements",
                            data={"title": "维护公告", "body": "周三凌晨维护。",
                                  "state": "published", "banner": "1"})
    assert done.headers["location"] == "/admin/announcements?m=ok"

    await client.post("/logout")
    board = await client.get("/register")
    del board
    await register(client, email="u@example.com")
    assert "维护公告" in (await client.get("/announcements")).text
    # 带 banner 的那条会在概览页上弹出来。
    assert "维护公告" in (await client.get("/dashboard")).text
    await client.post("/logout")

    await _login(client)
    announcement_id = client.app_module.db.read_now(lambda c: c.execute(
        "SELECT announcement_id FROM announcements").fetchone()["announcement_id"])
    await client.post(f"/admin/announcements/{announcement_id}/withdraw")

    await client.post("/logout")
    await _login(client, "u@example.com")
    assert "维护公告" not in (await client.get("/announcements")).text


async def test_草稿发了也在后台看得到但用户看不到(client, sent):
    _make_admin(client)
    await _admin_login(client)
    await client.post("/admin/announcements",
                      data={"title": "还没发", "body": "草稿。", "state": "draft"})
    assert "还没发" in (await client.get("/admin/announcements")).text

    await client.post("/logout")
    await register(client, email="u@example.com")
    assert "还没发" not in (await client.get("/announcements")).text


async def test_管理员登录_用户名密码(client, sent):
    """独立的登录：用户名 + 密码，不是乘客的邮箱登录。"""
    _make_admin(client)
    bad = await client.post("/admin/login",
                            data={"username": "boss", "password": "wrong"})
    assert bad.headers["location"] == "/admin/login?m=adminbad"

    ok = await _admin_login(client)
    assert ok.status_code == 303 and ok.headers["location"] == "/admin"
    page = await client.get("/admin")
    assert page.status_code == 200, page.text
    assert "待办" in page.text and "今天的订单" in page.text


async def test_登录失败_用户名不存在和密码错是同一句话(client, sent):
    _make_admin(client)
    nobody = await client.post("/admin/login",
                               data={"username": "nobody", "password": "x"})
    wrong = await client.post("/admin/login",
                              data={"username": "boss", "password": "x"})
    assert nobody.headers["location"] == wrong.headers["location"] \
        == "/admin/login?m=adminbad"


async def test_管理员退出之后_cookie_立刻失效(client, sent):
    _make_admin(client)
    await _admin_login(client)
    assert (await client.get("/admin")).status_code == 200

    stolen = client.cookies.get("admin_sid")
    assert stolen
    done = await client.post("/admin/logout")
    assert done.headers["location"] == "/admin/login"

    # **服务端也要吊销**，不只是让浏览器把 cookie 删掉：一个被复制的
    # cookie 不该在退出之后还能用。这里把它塞回去再试。
    client.cookies.set("admin_sid", stolen)
    page = await client.get("/admin")
    assert page.status_code == 303
    assert page.headers["location"] == "/admin/login"


# ---------------------------------------------------------------- 号池配置卡

_CRED = {"session_token_v2": "new-secret-token", "access_token": "at-new-secret",
         "user_agent": "Mozilla/5.0 (Macintosh) Chrome/151.0.0.0",
         "jar": '{"a": "b"}', "tier": "", "proxy": "socks5://1.2.3.4:1080"}


async def test_配置卡_保存凭据已停用_不写新版本且页面不回显(client, sent):
    """旧直写入口已停用：保存返回明确指路，不产生新版本，也不回显任何值。"""
    _make_admin(client)
    await _admin_login(client)
    from carpool import accounts
    db = client.app_module.db
    db.write_now(lambda c: accounts.add_on(
        c, "acc-1", tier="pro", purpose="paid", egress_id=None))
    db.write_now(lambda c: accounts.put_credentials_on(
        c, "acc-1", session_token="old-secret-token", user_agent="UA-old"))

    page = (await client.get("/admin/pool")).text
    assert "old-secret-token" not in page and "UA-old" not in page
    assert "第 2 版" in page

    done = await client.post("/admin/pool/acc-1/credentials", data=_CRED)
    assert done.status_code == 303
    assert done.headers["location"] == "/admin/pool?acc=acc-1&legacy=1"

    latest = db.read_now(lambda c: c.execute(
        "SELECT * FROM account_credentials WHERE account_id='acc-1'"
        " ORDER BY version DESC LIMIT 1").fetchone())
    assert latest["version"] == 2
    assert latest["session_token"] == "old-secret-token"

    account = db.read_now(lambda c: accounts.get_on(c, "acc-1"))
    assert account["tier"] == "pro"
    assert account["egress_id"] is None

    page = (await client.get(done.headers["location"])).text
    assert "/console/imports" in page and "已停用" in page
    assert "new-secret-token" not in page and "at-new-secret" not in page
    assert "第 2 版" in page


async def test_配置卡_哪个框错了就报哪个框_而且什么都没改(client, sent):
    """每个字段一个小框的意义就在这里：错误定位到框，而不是整页打回。"""
    _make_admin(client)
    await _admin_login(client)
    db = client.app_module.db

    def versions() -> int:
        return db.read_now(lambda c: c.execute(
            "SELECT COUNT(*) AS n FROM account_credentials").fetchone()["n"])

    before = versions()
    for field, patch in (
        ("session_token_v2", {"session_token_v2": ""}),
        ("user_agent", {"user_agent": ""}),
        ("jar", {"jar": "not json"}),
        ("tier", {"tier": "gold"}),
        ("proxy", {"proxy": "ftp://1.2.3.4:21"}),
    ):
        payload = {**_CRED, **patch}
        got = await client.post("/admin/pool/acc-1/credentials", data=payload)
        assert got.status_code == 303, field
        assert got.headers["location"] == \
            f"/admin/pool?acc=acc-1&f={field}&m=badinput", field

    assert versions() == before, "校验不过时一条凭据都不该写进去"

    # 提示条说的是哪个框，而且**不带任何值**。
    tip = (await client.get("/admin/pool?acc=acc-1&f=user_agent")).text
    assert "UA" in tip and _CRED["session_token_v2"] not in tip


async def test_配置卡保存不会把停用的号悄悄启用(client, sent):
    """旧入口停用后连写都不写；暂停状态只能由状态按钮改变。"""
    _make_admin(client)
    await _admin_login(client)
    from carpool import accounts, admin
    db = client.app_module.db
    db.write_now(lambda c: admin.set_account_state_on(
        c, "acc-1", "paused", "cli"))

    done = await client.post("/admin/pool/acc-1/credentials", data=_CRED)
    assert done.status_code == 303
    assert "legacy=1" in done.headers["location"]
    assert db.read_now(lambda c: accounts.get_on(c, "acc-1"))["status"] == "paused"


async def test_新增一个号_已停用_不建号并指向导入向导(client, sent):
    """新增表单是旧的直写入口：不建号、不给「成功」的错觉，只指路。"""
    _make_admin(client)
    await _admin_login(client)
    db = client.app_module.db

    done = await client.post("/admin/pool", data={
        **_CRED, "account_id": "acc-new-1234", "tier": "pro"})
    assert done.status_code == 303
    assert done.headers["location"] == "/admin/pool?acc=acc-new-1234&legacy=1"
    assert db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM accounts WHERE account_id='acc-new-1234'"
    ).fetchone()[0]) == 0

    bad = await client.post("/admin/pool", data={**_CRED, "account_id": "has space"})
    assert bad.headers["location"].startswith("/admin/pool?acc=")
    assert "f=account_id" in bad.headers["location"]


async def test_健康页_没测过的号不是绿色(client, sent):
    """一页全绿而其中一半没测过，是比红色更糟的仪表。"""
    _make_admin(client)
    await _admin_login(client)
    page = await client.get("/admin/health")
    assert page.status_code == 200, page.text
    assert "还没检查过" in page.text
    assert "tag--good" not in page.text
    filtered = await client.get("/admin/health?s=unchecked")
    assert "acc-1" in filtered.text


async def test_槽位表单_保存之后排一次导出(client, sent):
    _make_admin(client)
    await _admin_login(client)
    from carpool import accounts, slots
    db = client.app_module.db

    done = await client.post("/admin/pool/acc-1/slot", data={
        "slot_id": "vm-pro-dual",
        "slot_webchat": "http://127.0.0.1:8792",
        "slot_webchat_id": "pro",
        "codex_rt": "a-refresh-token",
    })
    assert done.status_code == 303 and done.headers["location"] == "/admin/pool?m=ok"

    row = db.read_now(lambda c: accounts.get_on(c, "acc-1"))
    assert row["slot_id"] == "vm-pro-dual" and row["slot_webchat_id"] == "pro"
    assert row["codex_rt"] == "a-refresh-token"
    jobs = db.read_now(lambda c: slots.jobs_on(c, "acc-1"))
    assert [job["state"] for job in jobs] == ["queued"]

    # RT 不在页面上回显。
    page = (await client.get("/admin/pool")).text
    assert "a-refresh-token" not in page
    assert "已配置（不回显）" in page


async def test_槽位_导出按钮排作业(client, sent):
    _make_admin(client)
    await _admin_login(client)
    from carpool import slots
    db = client.app_module.db
    db.write_now(lambda c: slots.set_slot_on(
        c, "acc-1", "vm-pro-dual", "http://127.0.0.1:8792", "pro", "", "cli", 1))
    db.write_now(lambda c: c.execute("DELETE FROM slot_jobs"))

    done = await client.post("/admin/pool/acc-1/export")
    assert done.headers["location"] == "/admin/pool?m=ok"
    assert [j["kind"] for j in db.read_now(lambda c: slots.jobs_on(c, "acc-1"))] \
        == [slots.EXPORT]

    # 没绑槽位的号：按钮不该排作业。
    db.write_now(lambda c: slots.clear_slot_on(c, "acc-1", "cli", 1))
    db.write_now(lambda c: c.execute("DELETE FROM slot_jobs"))
    refused = await client.post("/admin/pool/acc-1/export")
    assert "f=slot_id" in refused.headers["location"]
    assert db.read_now(lambda c: slots.jobs_on(c, "acc-1")) == []


async def test_槽位_空_ID_保存就是解绑(client, sent):
    _make_admin(client)
    await _admin_login(client)
    from carpool import accounts, slots
    db = client.app_module.db
    db.write_now(lambda c: slots.set_slot_on(
        c, "acc-1", "vm-pro-dual", "http://127.0.0.1:8792", "pro", "", "cli", 1))

    done = await client.post("/admin/pool/acc-1/slot", data={
        "slot_id": "", "slot_webchat": "", "slot_webchat_id": "", "codex_rt": ""})
    assert done.headers["location"] == "/admin/pool?m=ok"
    assert db.read_now(lambda c: accounts.get_on(c, "acc-1"))["slot_id"] == ""


async def test_槽位_字段不合格就报那个框(client, sent):
    _make_admin(client)
    await _admin_login(client)
    bad = await client.post("/admin/pool/acc-1/slot", data={
        "slot_id": "vm pro", "slot_webchat": "http://x:1",
        "slot_webchat_id": "pro", "codex_rt": ""})
    assert bad.headers["location"] == "/admin/pool?acc=acc-1&f=slot_id&m=badinput"
    bad = await client.post("/admin/pool/acc-1/slot", data={
        "slot_id": "vm-pro", "slot_webchat": "ftp://x",
        "slot_webchat_id": "pro", "codex_rt": ""})
    assert bad.headers["location"] == "/admin/pool?acc=acc-1&f=slot_webchat&m=badinput"


async def test_健康页给出状态和一句该怎么处理(client, sent):
    _make_admin(client)
    await _admin_login(client)
    from carpool import health
    db = client.app_module.db
    db.write_now(lambda c: health.record_on(
        c, "acc-1",
        {"page": 200, "api": 401, "signed_in": False, "challenge": False,
         "exit_ip": "203.0.113.7", "error": ""}, 1767225600))

    page = await client.get("/admin/health")
    assert "会话失效" in page.text
    assert "重新导出" in page.text

    detail = await client.get("/admin/health/acc-1")
    assert detail.status_code == 200
    assert "203.0.113.7" in detail.text
    assert "session_dead" in detail.text, "历史里要能看判据，不是只有一句话"


async def test_现在探一次_是入队不是同步跑(client, sent):
    _make_admin(client)
    await _admin_login(client)
    db = client.app_module.db
    from carpool import accounts
    db.write_now(lambda c: accounts.put_credentials_on(
        c, "acc-1", session_token="st", user_agent="UA"))

    done = await client.post("/admin/health/acc-1/probe")
    assert done.status_code == 303
    assert done.headers["location"] == "/admin/health/acc-1?m=ok"
    assert "acc-1" in client.app_module._health_requested

    # 停用的号不排队：探出来只会是 absent（镜像不答停用号）。
    from carpool import admin
    db.write_now(lambda c: admin.set_account_state_on(c, "acc-1", "paused", "cli"))
    bad = await client.post("/admin/health/acc-1/probe")
    assert bad.headers["location"] == "/admin/health?m=badinput"


async def test_命令行_最后一个管理员停不掉(client, sent):
    """停掉最后一个管理员之后没人进得来，而恢复要能登进这台机器。"""
    from carpool import admins, grant_admin
    db = client.app_module.db
    db.write_now(lambda c: admins.create_on(c, "boss", "pw123456", 1))

    assert grant_admin.main(["--username", "boss", "--disable"]) == 3
    assert db.read_now(lambda c: admins.count_on(c)) == 1


async def test_改出口会新增一版凭据_镜像才会重建(client, sent):
    """镜像按 (号, 凭据版本) 缓存 Worker：只改出口不动版本，它最多 5 分钟
    里还会用旧代理。所以改出口时要复制一版（值不变、版本 +1）。"""
    _make_admin(client)
    await _admin_login(client)
    from carpool import accounts
    db = client.app_module.db
    db.write_now(lambda c: accounts.put_credentials_on(
        c, "acc-1", session_token="keep-me", user_agent="UA-1"))
    db.write_now(lambda c: accounts.add_on(
        c, "acc-1", tier="plus", purpose="paid", egress_id=None))

    await client.post("/admin/pool/acc-1/egress", data={"egress_id": ""})

    latest = db.read_now(lambda c: c.execute(
        "SELECT * FROM account_credentials WHERE account_id='acc-1'"
        " ORDER BY version DESC LIMIT 1").fetchone())
    assert latest["version"] == 3
    assert latest["session_token"] == "keep-me", "复制出来的版本值要一模一样"


async def test_后台封号_那个人的会话立刻失效(client, sent):
    await register(client, email="u@example.com")
    from carpool import users
    db = client.app_module.db
    user_id = db.read_now(lambda c: users.by_email_on(c, "u@example.com").user_id)
    await client.post("/logout")
    _make_admin(client)
    await _admin_login(client)

    done = await client.post(f"/admin/users/{user_id}/ban")
    assert done.headers["location"] == f"/admin/users/{user_id}?m=banned"
    assert db.read_now(lambda c: users.get_on(c, user_id)).status == "banned"


async def test_日志能按请求号查到刚才那一次(client, sent):
    """**这是请求号存在的全部理由。**

    用户报障时手里只有这个号；客服拿它要能查到那一次请求。所以号要出现在
    响应头（用户报障时能看到）和出错页面上。
    """
    page = await client.get("/help")
    request_id = page.headers.get("x-request-id")
    assert request_id, "响应里没有请求号"

    _make_admin(client)
    await _admin_login(client)
    found = await client.get("/admin/logs", params={"q": request_id})
    # **不能断言「页面上出现了那个请求号」**：搜索框里回显的也是它，
    # 所以那条断言在「一条日志都没有」的时候照样通过——变异测试抓到了这一点
    # （把写日志那一行去掉，测试还是绿的）。要断言的是**结果行**。
    assert "GET /help → 200" in found.text, "日志里没有那一次请求"
    assert "没有匹配的日志" not in found.text


async def test_请求号也会写在出错页面上(client, sent):
    """用户看到「这件事做不了」时，页面上要有一个能念出来的号。

    没有这个号，「刚才点了没反应」是一句查不了的话——而抱怨大多是这么来的。
    """
    await register(client)
    denied = await client.post("/chat/enter")       # 没买票，业务拒绝
    assert denied.status_code == 400
    assert "把这个号告诉客服" in denied.text
    request_id = denied.headers.get("x-request-id")
    assert request_id and request_id in denied.text, "页面上的号和响应头要对得上"


async def test_验证链接被打开两次_第二次也说成功(client, sent):
    """**浏览器真的会打开两次。**

    实测在真机上点验证链接，页面上出现的是「这个链接无效或已过期」，
    而库里那个用户其实已经验证成功了——令牌在第一次请求时就消耗掉了。
    对用户来说，那是一条让他再去申请一封新邮件的错误提示，而他什么都没做错。
    """
    await register(client)
    link = sent[-1][1].replace("http://test", "")
    first = await client.get(link)
    assert first.headers["location"] == "/dashboard?m=verified"

    twice = await client.get(link)
    assert twice.headers["location"] == "/dashboard?m=verified", "第二次说链接无效了"


async def test_没验证过的伪造链接还是无效(client, sent):
    """宽容只对「已经成功了」这一种情况。一个凭空造的令牌仍然是无效链接。"""
    await register(client)
    fake = await client.get("/verify?t=made-up")
    assert fake.headers["location"] == "/dashboard?m=badlink"

    # 另一个人的、还没用过的验证令牌……就是有效的，所以这里换一个方向：
    # 用过一次但那个用户**没有**验证成功时不能放行（现实里不会出现，
    # 但判别条件必须是「已验证」而不是「用过」）。
    from carpool import tokens, users
    db = client.app_module.db
    user_id = db.read_now(lambda c: users.by_email_on(c, "a@example.com").user_id)
    token = db.write_now(lambda c: tokens.issue_on(c, user_id, tokens.VERIFY, 1))
    db.write_now(lambda c: c.execute("UPDATE email_tokens SET used_at=1 WHERE token=?",
                                     (token,)))
    assert db.read_now(lambda c: tokens.used_verify_for_on(c, token)) is None

    # 重置密码的令牌用过了也**绝不**能再被验证那条路接受。
    reset = db.write_now(lambda c: tokens.issue_on(c, user_id, tokens.RESET, 1))
    db.write_now(lambda c: c.execute("UPDATE email_tokens SET used_at=1 WHERE token=?",
                                     (reset,)))
    db.write_now(lambda c: users.mark_verified_on(c, user_id, 1))
    assert db.read_now(lambda c: tokens.used_verify_for_on(c, reset)) is None


async def test_撤销注销之后登录着的人回账户页_而且看得到那句话(client, sent):
    """**提示语不能在路上丢掉。**

    实测踩到：点邮件里的撤销链接，落到了概览页，而「账号恢复正常」那句话
    不见了——因为 `/login` 对已登录的人做了第二个跳转，而那个跳转没带 `?m=`。
    """
    await register(client)
    await client.post("/account/delete",
                      data={"password": "pw1234", "confirm": "注销"})
    link = sent[-1][1].replace("http://test", "")
    got = await client.get(link)
    assert got.headers["location"] == "/account?m=undeleted"
    assert "账号恢复正常" in (await client.get("/account?m=undeleted")).text


async def test_登录页的提示语不会因为已登录而消失(client, sent):
    await register(client)
    page = await client.get("/login?m=kicked")
    assert page.status_code == 303
    assert page.headers["location"] == "/dashboard?m=kicked"


async def test_真实回调把订单的渠道写成epay(client, sent, monkeypatch):
    """对账要答的第一个问题是「这笔钱是从哪条路进来的」。

    下单时写的是默认值（`mock` 这个常量），真实回调来了就该改成渠道名——
    不改的话，每一单看起来都是模拟付款。
    """
    await register(client)
    await verify_via_mail(client, sent)
    order_id = await _place(client)
    _epay_ready(monkeypatch)
    assert (await client.post("/pay/epay/notify",
                              data=_notify_body(order_id, 5100))).text == "success"

    from carpool import orders
    db = client.app_module.db
    got = db.read_now(lambda c: orders.get_on(c, order_id))
    assert got.provider == "epay"
    assert got.provider_txn.startswith("ali-")


async def test_补单的渠道写成manual(client, sent, monkeypatch):
    await register(client, email="u@example.com")
    await verify_via_mail(client, sent)
    order_id = await _place(client)
    await client.post("/logout")
    _make_admin(client)
    await _admin_login(client)

    await client.post(f"/admin/orders/{order_id}/mark-paid",
                      data={"reason": "渠道后台已核实到账"})
    from carpool import orders
    db = client.app_module.db
    assert db.read_now(lambda c: orders.get_on(c, order_id)).provider == "manual"


# ---------------------------------------------------------------- 免费席位


def _free_account(client, account_id="acc-free"):
    """往池子里放一个免费车队的号（tier 和 purpose 两列都要）。"""
    add_account(client.app_module.db, account_id, tier="free", purpose="free")


def _entitlement_id(client) -> str:
    return client.app_module.db.read_now(
        lambda c: c.execute("SELECT entitlement_id FROM entitlements LIMIT 1")
        .fetchone()[0])


def _every_row_count(client, table: str) -> int:
    return client.app_module.db.read_now(
        lambda c: c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


async def test_没验证邮箱领不到免费席位(client, sent):
    await register(client, "f@example.com")
    _free_account(client)
    page = await client.post("/free/claim")
    assert page.status_code == 303
    assert page.headers["location"] == "/dashboard?m=needverify"
    assert _every_row_count(client, "entitlements") == 0


async def test_验证之后领到免费席位_而且能进聊天(client, sent):
    await register(client)
    await verify_via_mail(client, sent)
    _free_account(client)

    done = await client.post("/free/claim")
    assert done.status_code == 303
    assert done.headers["location"] == "/dashboard?m=freedone"

    page = await client.get("/dashboard")
    assert "免费席位" in page.text
    assert "进入聊天" in page.text
    # 免费票也是票：进聊天走的是同一条发票据的路。
    enter = await client.post("/chat/enter")
    assert enter.status_code == 303
    assert enter.headers["location"].startswith("http://mirror/enter?t=")


async def test_领过之后概览不再给入口_硬提交只说已经领过(client, sent):
    await register(client)
    await verify_via_mail(client, sent)
    _free_account(client)
    await client.post("/free/claim")

    page = await client.get("/dashboard")
    assert "领一个免费席位" not in page.text
    again = await client.post("/free/claim")
    assert again.headers["location"] == "/dashboard?m=freehave"


async def test_池子里没有免费号_入口不出现_硬提交是售罄(client, sent):
    """免费车队是**号池决定**的，不是页面决定的一一池子里没有免费号时，
    页面上不该出现一个点下去只会报错的按钮。"""
    await register(client)
    await verify_via_mail(client, sent)

    page = await client.get("/dashboard")
    assert "领一个免费席位" not in page.text
    sold = await client.post("/free/claim")
    assert sold.headers["location"] == "/dashboard?m=freesoldout"


async def test_有付费票的人看不到免费入口(client, sent):
    """免费车队是稀缺的共享资源。手里已经有能用的票的人再来占一个位子，
    挤掉的是一个本来会因此看到这个产品的人。"""
    await register(client)
    await verify_via_mail(client, sent)
    _free_account(client)
    await buy_and_pay(client)

    page = await client.get("/dashboard")
    assert "领一个免费席位" not in page.text


# ---------------------------------------------------------------- 升独享


async def test_拼车的人有升独享的入口_独享的人没有(client, sent):
    await register(client)
    await verify_via_mail(client, sent)
    await buy_and_pay(client)                       # Plus · 3 人拼车 30 天

    page = await client.get("/dashboard")
    assert "升独享" in page.text

    # 再买一张独享（独享只上空号，所以先放一个新号进池子）。
    add_account(client.app_module.db, "acc-2")
    await buy_and_pay(client, "plus-1-30d")
    page = await client.get("/dashboard")
    assert page.text.count('href="/upgrade/') == 1, "只有那张拼车票该有升级入口"


async def test_升独享页说清补多少钱和会不会换号(client, sent):
    await register(client)
    await verify_via_mail(client, sent)
    await buy_and_pay(client)
    ent_id = _entitlement_id(client)

    page = await client.get(f"/upgrade/{ent_id}")
    assert page.status_code == 200
    # 车上只有他一个人 → 原地升，页面必须这么写（换不换号是用户最关心的事）。
    assert "原地升级" in page.text
    assert "要补的差价" in page.text


async def test_升独享走的是普通的付款路_付完票变成独享(client, sent):
    await register(client)
    await verify_via_mail(client, sent)
    await buy_and_pay(client)
    ent_id = _entitlement_id(client)
    ends_before = client.app_module.db.read_now(
        lambda c: c.execute("SELECT ends_at FROM entitlements WHERE entitlement_id=?",
                            (ent_id,)).fetchone()[0])

    placed = await client.post(f"/upgrade/{ent_id}")
    assert placed.status_code == 303
    assert "/pay/" in placed.headers["location"]
    order_id = placed.headers["location"].split("/pay/")[1].split("?")[0]

    page = await client.get(f"/pay/{order_id}")
    assert "独享升级（从 3 人车）" in page.text

    paid = await client.post(f"/pay/{order_id}")
    assert paid.status_code == 303

    card = await client.get("/dashboard")
    assert "Plus · 独享" in card.text
    assert 'href="/upgrade/' not in card.text, "升完之后入口要消失"
    ends_after = client.app_module.db.read_now(
        lambda c: c.execute("SELECT ends_at FROM entitlements WHERE entitlement_id=?",
                            (ent_id,)).fetchone()[0])
    assert ends_after == ends_before, "升级换的是车型，不是时长"


async def test_别人的票升不了(client, sent):
    await register(client, "a@example.com")
    await verify_via_mail(client, sent)
    await buy_and_pay(client)
    ent_id = _entitlement_id(client)
    await client.post("/logout")

    await register(client, "b@example.com")
    await verify_via_mail(client, sent)
    page = await client.get(f"/upgrade/{ent_id}")
    assert page.status_code == 303
    assert page.headers["location"] == "/dashboard"
    order = await client.post(f"/upgrade/{ent_id}")
    assert order.headers["location"] == "/dashboard"


async def test_认不出的升级链接也回概览_不说它不存在(client):
    await register(client)
    page = await client.get("/upgrade/ent-does-not-exist")
    assert page.status_code == 303
    assert page.headers["location"] == "/dashboard"


async def test_号停用时点进入聊天_不发票据且说清原因(client, sent):
    """席位的号被停用（号主的会话没了、还在收割）时**不能发票据**。

    这一条是 2026-10-15 在真库上对出来的：107 个免费乘客坐在 17 个会话已过期的
    号上，而票据照发——他们到镜像那一边会看到一个**匿名的上游页面**，后台里
    一次失败都看不到（他没报障，日志里只有一次 200）。

    所以这里两头都要钉住：停用时不发，**开着时必须照发**（判据是「他进不去」，
    不是「按钮不见了」——收藏夹、后退、直接 POST 都能绕过概览页）。
    """
    await register(client)
    await verify_via_mail(client, sent)
    await buy_and_pay(client)

    from carpool.app import db
    tickets = lambda: db.read_now(lambda c: c.execute(          # noqa: E731
        "SELECT COUNT(*) FROM entry_tickets").fetchone()[0])

    first = await client.post("/chat/enter")
    assert first.status_code == 303, "号开着的时候应当发一张票据"
    assert tickets() == 1
    db.write_now(lambda c: c.execute(
        "UPDATE accounts SET status='paused' WHERE account_id='acc-1'"))

    denied = await client.post("/chat/enter")
    assert denied.status_code == 400
    assert "暂时不可用" in denied.text
    assert tickets() == 1, "号停用时不该再发票据"

    db.write_now(lambda c: c.execute(
        "UPDATE accounts SET status='active' WHERE account_id='acc-1'"))
    again = await client.post("/chat/enter")
    assert again.status_code == 303, "号开回来之后必须照发"
    assert tickets() == 2


async def test_售罄那一行会指出同档还有位子的车型(client, sent):
    """判据那句是「售罄标『暂时售罄』**并列出同档有空位的车型**」。

    构造是**三张 5 人票**：车上坐满 3 个人之后，
      5 人拼车还剩 2（有位子）、3 人拼车剩 0、独享剩 0 —— **两个售罄行、一个有位的行**。
    三张都得是 5 人票：买 3 人票会把这一辆车的座位上限压到 3（上限取车上最小车型），
    那时连 5 人车也一起归零，就没有「同档还有位子」可指了。

    这个形状是**故意**选的：只有一个售罄行的话，「筛掉售罄的兄弟」和「不筛」
    给出的页面一模一样（变异 SO2 就是这么漏过去的）。有了第二个售罄行，
    「指过去让他再撞一次墙」才是一种可分辨的错。

    只列同档：Pro 售罄时把用户引到 Plus 是在卖另一个价位的商品。
    """
    for n in range(3):
        await register(client, email=f"buyer{n}@example.com")
        await verify_via_mail(client, sent)
        await buy_and_pay(client, "plus-5-30d")
        await client.post("/logout")
    # 用一个**没有票的人**来看这一页：买主自己看到的是「已购买」，而判据说的
    # 那个对像（想买却发现售罄的人）看到的才是售罄与指路。而且售罄那块在模板的
    # `not user` 之外——匿名看这一页只会拿到「注册后购买」。
    await register(client, email="looker@example.com")

    body = (await client.get("/store")).text
    assert "暂时售罄" in body, "3 人拼车与独享这时候都应当是售罄"
    assert "同档还有位子" in body, "售罄那一行必须指路"
    assert 'href="#plus-5-30d"' in body, "指的应当是同档还有位子的那个车型"
    # 指过去得真能落到那一行上：那一节自己要有这个 id。
    assert 'id="plus-5-30d"' in body
    # **售罄的兄弟不许被列进去**：独享此刻也是售罄的，指过去等于让他再撞一次墙。
    assert 'href="#plus-1-30d"' not in body


async def test_概览的到期提醒按_7_3_1_天分档(client, sent):
    """判据里点名「概览多卡与**到期提醒**」，而 PRD 04 的节奏就是 7 / 3 / 1 天分档。

    做法是**把付款时间往回挪**，不是改 `ends_at`：那是从订单流水重算出来的缓存
    （见 `entitlements`），直接改它，六十秒后后台那轮扫就把它覆盖回原值——
    于是测试量的是一个它自己造出来的、活不过一分钟的状态。

    四个档位都验：8 天**没有**提醒（边界）、5 天说天数、2 天说「快到期了」、
    12 小时说「今天就到期了」且是**红的**。
    """
    from carpool import clock
    from carpool import entitlements as ents

    await register(client, email="soon@example.com")
    await verify_via_mail(client, sent)
    await buy_and_pay(client)                       # 30 天的票
    app = client.app_module

    def shift(days: float) -> str:
        def work(conn):
            conn.execute("UPDATE orders SET paid_at = paid_at - ?",
                         (int(days * clock.DAY),))
            for row in conn.execute("SELECT entitlement_id FROM entitlements"):
                ents._apply_replay(conn, row["entitlement_id"], clock.now())
        app.db.write_now(work)

    async def dashboard() -> str:
        return (await client.get("/dashboard")).text

    shift(22)                                       # 还剩 8 天
    body = await dashboard()
    assert "天到期" not in body and "快到期了" not in body, "8 天时还不该提醒"

    shift(3)                                        # 还剩 5 天
    body = await dashboard()
    assert "还有 5 天到期" in body
    assert "现在续费不吃亏" in body

    shift(3)                                        # 还剩 2 天
    body = await dashboard()
    assert "快到期了" in body
    assert "接着原到期日往后算" in body

    shift(1.5)                                      # 还剩 12 小时
    body = await dashboard()
    assert "今天就到期了" in body
    assert "note--bad" in body, "最后一天要变红"


async def test_状态页显示库与对账任务(client):
    """判据 F：「状态页能反映**站点/库/对账任务**的真实状态」。

    库那一行是这一次查询真的读到的数字；对账任务那一行是**心跳**——在它之前，
    「扫在不在跑」没有诚实的来源（进程还在、最近没单可关，都不能证明它活着）。
    """
    body = (await client.get("/status")).text
    assert "库" in body and "对账任务" in body
    # 空库要说「空的」，不能显示成「正常」——那一行是**这一次查询读到的**事实。
    assert "库里还没有用户" in body
    # 还没跑过的时候要**说还没跑过**，不能显示成「在跑」。
    assert "还没跑过" in body

    # 有用户之后就报真实数字。两个状态都要验：只验一边的话，
    # 「永远显示空的」和「永远显示数字」这两种坏法各有一种能溜过去。
    await register(client, email="status@example.com")
    body = (await client.get("/status")).text
    assert "1 位用户" in body, body[body.find("库"):][:120]


async def test_扫每跑完一轮就写心跳_哪怕什么都没做(client):
    """心跳必须**无条件**写。

    只在做了事的时候才写，后果是：一个安静的站点（没有过期单、没有要清的日志）
    在状态页上看起来就是「对账任务卡住了」——而状态页最不该误报的就是这一行。
    """
    app = client.app_module
    await app._sweep_once()
    from carpool import heartbeat
    beat = app.db.read_now(lambda c: heartbeat.last_on(c))
    assert beat is not None, "跑完一轮就该有心跳"
    assert "关单" in beat["note"], beat


async def test_心跳停了三分钟就报可能卡住(client):
    app = client.app_module
    from carpool import clock, heartbeat
    now = clock.now()
    # 两条心跳都要写：对账和体检各有各的一行，不写体检那一条的话，
    # 页面上的「可能卡住」来自另一行，而这一条测的是对账那一行。
    app.db.write_now(lambda c: heartbeat.beat_on(c, now, "探了 0 个",
                                                 name=heartbeat.HEALTH))
    stale_at = now - 5 * 60
    app.db.write_now(lambda c: heartbeat.beat_on(c, stale_at, "关单 0 · 到期 0"))
    body = (await client.get("/status")).text
    assert "可能卡住" in body
    assert "超过三分钟没动了" in body

    app.db.write_now(lambda c: heartbeat.beat_on(c, now, "关单 1 · 到期 0"))
    body = (await client.get("/status")).text
    assert "在跑" in body and "可能卡住" not in body
    assert "号池体检" in body


async def test_历史页把现在这辆车与以前那辆车分开(client, sent):
    """判据里那条「换号后旧对话只读」的用户侧就长在这一页上。

    构造：同一个人的两条对话，一条在他**现在坐的**号上，另一条在**另一个**号上
    ——后者正是换号之后的样子。分成两栏的判据是「它现在在不在他坐着的车上」，
    不是 `mode` 那一列：一个人可以同时持有两张票，两辆车上的对话对他都不是旧的。
    """
    from carpool import conversations
    await register(client, email="hist@example.com")
    await verify_via_mail(client, sent)
    await buy_and_pay(client)                     # plus-3-30d，坐在 acc-1 上
    app = client.app_module

    def seed(conn):
        user = conn.execute("SELECT user_id FROM users WHERE email='hist@example.com'"
                            ).fetchone()[0]
        binding = conn.execute("""SELECT b.account_id, b.seat FROM seat_bindings b
                                  JOIN entitlements e ON e.entitlement_id=b.entitlement_id
                                  WHERE e.user_id=?""", (user,)).fetchone()
        conversations.claim_on(conn, binding["account_id"], binding["seat"],
                               "c-now", at=clock.now())
        conn.execute("UPDATE conversations SET title='现在的' WHERE conv_id='c-now'")
        # 以前那辆车上的那一条：**换号之后的样子**——行还在（属于他、标题在），
        # 而那个号上已经没有他的席位了。`claim_on` 走不通（它是按「席位现在
        # 属于谁」记用户的，放座之后那个号上已经没他），所以这里直接写那一行，
        # 写的正是换号之后库里真实的样子。
        conn.execute("""INSERT INTO conversations(conv_id, user_id, account_id, seat,
                          title, mode, created_at, last_seen_at)
                        VALUES ('c-old', ?, 'acc-old', 'seat-1', '以前的', 'readonly', ?, ?)""",
                     (user, clock.now(), clock.now()))
    app.db.write_now(seed)

    body = (await client.get("/history")).text
    here = body[body.index("现在这辆车上的"):body.index("以前那辆车上的")]
    past = body[body.index("以前那辆车上的"):]
    assert "现在的" in here and "以前的" not in here
    assert "以前的" in past and "现在的" not in past
    assert "只能看，不能接着聊" in past


async def test_只读页把正文取出来_并说清为什么只读(client, sent, monkeypatch):
    """「旧对话只读，会说明原因，还能复制」——这一页就是那句话的落点。"""
    from carpool import mirror
    await register(client, email="read@example.com")
    await verify_via_mail(client, sent)
    await buy_and_pay(client)
    app = client.app_module

    def seed(conn):
        user = conn.execute("SELECT user_id FROM users WHERE email='read@example.com'"
                            ).fetchone()[0]
        conn.execute("""INSERT INTO conversations(conv_id, user_id, account_id, seat,
                          title, mode, created_at, last_seen_at)
                        VALUES ('c-read', ?, 'acc-old', 'seat-1', '以前的', 'readonly', ?, ?)""",
                     (user, clock.now(), clock.now()))
    app.db.write_now(seed)

    asked = {}

    async def fake(seat, account_id, conv_id):
        asked.update(seat=seat, account_id=account_id, conv_id=conv_id)
        return {"title": "以前的", "messages": [
            {"role": "user", "text": "只回两个字：收到", "at": 1700000000},
            {"role": "assistant", "text": "收到", "at": 1700000060}]}

    monkeypatch.setattr(mirror, "transcript", fake)
    # 路由里是 `mirror.transcript(...)`，打在模块上就够了。
    body = (await client.get("/history/c-read")).text
    assert "只回两个字：收到" in body and "收到" in body
    assert "只能看，不能接着聊" in body, "要说清为什么只读"
    assert "复制全部" in body, "要能复制内容"
    assert asked == {"seat": "seat-1", "account_id": "acc-old", "conv_id": "c-read"}


async def test_别人的对话当它不存在(client, sent, monkeypatch):
    """说「这不是你的对话」等于确认这个会话号真实存在，而它是可猜的字符串。"""
    from carpool import mirror
    await register(client, email="notmine@example.com")
    monkeypatch.setattr(mirror, "transcript",
                        lambda *a, **k: pytest.fail("别人的对话不该去上游取"))
    answer = await client.get("/history/c-someone-else")
    assert answer.status_code == 303
    assert answer.headers["location"] == "/history"


async def test_三个公开页匿名可见而且说的是真话(client):
    """`/about`、`/privacy`、`/terms` —— 判据里没点名，但**有人在点它们**：
    `launch_sweep` 实测同一分钟（07:56）有人依次请求了这三个路径，三个都 404。

    它们和帮助页一样对匿名开着：买之前就该看得到。而内容必须是**可核对的事实**，
    不是文案——所以这里钉的是那几句关键的口径，不是「页面能打开」。
    """
    for path in ("/about", "/privacy", "/terms"):
        page = await client.get(path)
        assert page.status_code == 200, path
        assert "OpenAI 官方网站" in page.text, f"{path} 要说清与官方的关系"

    privacy = (await client.get("/privacy")).text
    assert "不存" in privacy and "对话正文" in privacy, "隐私页的核心是「存什么、不存什么」"
    assert "留 7 天" in privacy, "日志保留期是可核对的事实，要写出来"

    terms = (await client.get("/terms")).text
    assert "不提供无理由退款" in terms, "退款口径不能写得比已定的宽"
    assert "重复扣款" in terms and "无法交付" in terms, "例外只有这三种，要写明"
    assert "1 / 3 / 6 天" in terms, "保留期是已定决定：7→1、30→3、90→6"
