"""进入票据与聊天域路由的规则层测试（方案 6.3）。

两件事在这里守着：
  1. **票据是一次性的**——四跳压成一跳，不能把票据的性质一起压掉
  2. **路由顺序**——通配路由吃掉 `/backend-api/*` 不会报错，只会让所有接口返回 HTML
"""
import asyncio
import json

import pytest

from chatshare import clock, config
from chatshare.errors import Denied, NotFound
from chatshare.mirror import entry
from chatshare.pool import accounts
from chatshare.site import routes_chat, session
from chatshare.upstream.client import Upstream, UpstreamNetworkError


def run(coro):
    return asyncio.run(coro)


def _user(db, name="u_test0000000000000001"):
    with db.write() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users(user_id, email, password_hash, created_at)"
            " VALUES (?,?,?,?)",
            (name, f"{name}@example.com", "x", clock.now()))
    return name


def _seat_on(db, user_id, account_id, *, vehicle=3, tier="plus"):
    """给这个用户放一个正在生效的席位。"""
    with db.write() as conn:
        ent = f"e_{user_id[-8:]}"
        conn.execute(
            """INSERT OR REPLACE INTO entitlements(
                   entitlement_id, user_id, tier, vehicle, starts_at, ends_at, state, created_at)
               VALUES (?,?,?,?,?,?, 'active', ?)""",
            (ent, user_id, tier, vehicle, clock.now(),
             clock.now() + 30 * clock.DAY, clock.now()))
        conn.execute(
            """INSERT INTO seats(entitlement_id, account_id, state, reason, assigned_at)
               VALUES (?,?, 'active', 'assign', ?)""",
            (ent, account_id, clock.now()))
    return ent


# ---------------------------------------------------------------- 席位解析

def test_没有权益的用户被挂到公益车队上(db, seed):
    """**Free 档是引流入口，不能进不去。**

    这一段以前是「没有席位就拒」，而 `mount_trial` / `mount_free` 写好了却没有任何
    调用点——结果是新注册的免费用户一进聊天就被告知「你没有可用的席位」，
    Free 档等于不存在。现在没有就给他挂一个。
    """
    seed("a_free000000000000001", plan="free")
    user = _user(db)

    seat = run(entry.resolve_seat(db, user))

    assert seat.tier == "free"
    assert seat.exclusive is False
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM free_mounts WHERE user_id=?",
                            (user,)).fetchone()[0] == 1


def test_还有体验次数的用户上拼车号(db, seed):
    """体验次数就是「试一下 Plus」，所以他还剩次数时上的是拼车号、不是公益车队。"""
    plus = seed("a_plus000000000000001", plan="plus")
    seed("a_free000000000000001", plan="free")
    user = _user(db)
    with db.write() as conn:
        conn.execute(
            "INSERT INTO credit_entries(user_id, amount, source, expires_at, at)"
            " VALUES (?, 10, 'signup', ?, ?)", (user, clock.now() + clock.DAY, clock.now()))

    seat = run(entry.resolve_seat(db, user))

    assert seat.account_id == plus
    assert seat.tier == "plus"


def test_挂了之后不会每次都重新挑(db, seed):
    """解析在每一个聊天请求上都会跑。每次都重新挑会让用户在不同的号之间跳。"""
    seed("a_free000000000000001", plan="free")
    user = _user(db)

    first = run(entry.resolve_seat(db, user))
    second = run(entry.resolve_seat(db, user))

    assert first.account_id == second.account_id
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM free_mounts WHERE user_id=?",
                            (user,)).fetchone()[0] == 1


def test_付费席位优先于试用(db, seed):
    account = seed()
    user = _user(db)
    _seat_on(db, user, account)

    with db.write() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO egress(egress_id, url, label) VALUES ('g_x','http://x','x')")
        conn.execute(
            """INSERT INTO accounts(account_id, plan_type, status, egress_id, fingerprint, created_at)
               VALUES ('a_trial00000000000001','plus','normal','g_x','{}',?)""", (clock.now(),))
        conn.execute(
            """INSERT INTO trial_mounts(user_id, account_id, state, mounted_at)
               VALUES (?, 'a_trial00000000000001', 'active', ?)""", (user, clock.now()))

    seat = run(entry.resolve_seat(db, user))
    assert seat.account_id == account, "有钱的席位优先"


def test_独享档由车型判定(db, seed):
    account = seed()
    user = _user(db)
    _seat_on(db, user, account, vehicle=1)

    seat = run(entry.resolve_seat(db, user))
    assert seat.exclusive is True


def test_试用与拼车都不是独享(db, seed):
    account = seed()
    user = _user(db)
    _seat_on(db, user, account, vehicle=3)
    assert run(entry.resolve_seat(db, user)).exclusive is False


# ---------------------------------------------------------------- 票据

def test_票据能用一次(db, seed):
    """**这是安全边界。** 压掉的三跳不能把一次性一起压掉。"""
    account = seed()
    user = _user(db)
    _seat_on(db, user, account)

    ticket, seat = run(entry.issue(db, user))
    assert seat.account_id == account

    used = run(entry.consume(db, ticket))
    assert used.account_id == account

    with pytest.raises(NotFound):
        run(entry.consume(db, ticket))


def test_票据过期就失效(db, seed):
    account = seed()
    user = _user(db)
    _seat_on(db, user, account)
    ticket, _ = run(entry.issue(db, user))

    with clock.frozen(clock.now() + entry.TICKET_TTL + 1):
        with pytest.raises(NotFound):
            run(entry.consume(db, ticket))


def test_票据不存在与已用过说同一句话(db, seed):
    """区分开只是告诉试探的人哪一步对了。"""
    account = seed()
    user = _user(db)
    _seat_on(db, user, account)
    ticket, _ = run(entry.issue(db, user))
    run(entry.consume(db, ticket))

    with pytest.raises(NotFound) as used:
        run(entry.consume(db, ticket))
    with pytest.raises(NotFound) as missing:
        run(entry.consume(db, "no-such-ticket"))
    assert str(used.value) == str(missing.value)


def test_票据把席位绑在服务端(db, seed):
    """浏览器不能自己报一个账号编号过来。"""
    first = seed("a_first00000000000001")
    second = seed("a_second000000000002")
    user = _user(db)
    _seat_on(db, user, first)

    ticket, _ = run(entry.issue(db, user))

    # 换号之后旧票据仍然指向发票据那一刻的号——这正是「绑定」的意思。
    with db.write() as conn:
        conn.execute("UPDATE seats SET account_id=? WHERE account_id=?", (second, first))

    assert run(entry.consume(db, ticket)).account_id == first


def test_聊天域没配时不留副作用(db, seed, monkeypatch):
    """聊天域没配是一个**配置错误**，而 `resolve_seat` 会顺手给免费用户挂一个号——
    那是一次真实的写入。先写再失败的话，库里会留下一张永远用不到的票据和一个挂载，
    而错误信息指向的是配置，没人会往这里查。"""
    from dataclasses import replace
    seed("a_free000000000000001", plan="free")
    user = _user(db)
    monkeypatch.setattr(config, "settings",
                        replace(config.settings, chat_origins={}))

    with pytest.raises(Denied, match="聊天域未配置"):
        run(entry.issue(db, user))

    with db.read() as conn:
        # **票据不能留**：那张票据永远用不到，而它是一条一次性的凭据类记录。
        assert conn.execute("SELECT COUNT(*) FROM entry_tickets").fetchone()[0] == 0
        # 挂载留着没关系，而且是对的：他确实是个免费用户，配置修好之后他再进来
        # 还是坐这个号。`resolve_seat` 的写入本身就是「这个人开始用聊天了」，
        # 与域名配没配无关。


def test_过期票据会被清掉(db, seed):
    account = seed()
    user = _user(db)
    _seat_on(db, user, account)
    run(entry.issue(db, user))

    with clock.frozen(clock.now() + entry.TICKET_TTL + 1):
        assert run(entry.sweep_expired(db)) == 1


# ---------------------------------------------------------------- 路由顺序

def test_接口路由注册在通配路由之前():
    """Starlette 按注册顺序匹配。通配路由放在前面会把 `/backend-api/*`
    全吃成页面请求——**而且不会报错**，只会让所有接口返回 HTML。
    这种错第一次发现通常是「官方好像改版了」。"""
    app = routes_chat.create_chat_app()
    paths = [r.path for r in app.routes]
    assert paths.index("/backend-api/{path:path}") < paths.index("/{path:path}")
    assert paths.index("/backend-alt/{path:path}") < paths.index("/{path:path}")
    assert paths.index("/enter") < paths.index("/{path:path}")
    assert paths.index("/chat/exit") < paths.index("/{path:path}")
    # 沙箱资源也必须排在兜底路由之前，否则研究面板的资源会被当成页面取。
    assert paths.index("/sandbox/{path:path}") < paths.index("/{path:path}")


def test_聊天域和主站是两个应用():
    """生产上它们是两台机器（入口在洛杉矶、聊天页在 Buffalo）。
    合成一个应用会让我们以为它们在一起，部署时才发现分不开。"""
    from chatshare.site.app import create_app
    assert create_app is not routes_chat.create_chat_app
    chat_paths = {r.path for r in routes_chat.create_chat_app().routes}
    assert "/chat/enter" not in chat_paths


def test_主站有进入口(db, seed):
    paths = [r.path for r in routes_chat.router.routes]
    assert "/chat/enter" in paths


def test_进入口跳到聊天域并带上票据(db, seed, monkeypatch):
    """四跳压成一跳：一次 303 就到最终地址。"""
    account = seed()
    user = _user(db)
    _seat_on(db, user, account)

    response = run(routes_chat.enter_chat(db=db, user=type("U", (), {"user_id": user})()))

    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith(config.settings.chat_origins["plus"] + "/enter?t=")
    ticket = location.split("t=", 1)[1]
    assert run(entry.consume(db, ticket)).account_id == account


def test_未登录访问聊天域不回弹到自己(db, seed):
    """**这一条是线上抓到的。** 聊天域没有登录页，以前被拒时弹的是聊天域自己的
    `/login`——它落到兜底路由、又触发一次拒绝、再弹一次……浏览器的表现是
    「重定向次数过多」。登录页在主站，聊天域只知道主站。"""
    import httpx
    from chatshare.site import routes_chat as rc

    app = rc.create_chat_app(db=db)

    async def flow():
        transport = httpx.ASGITransport(app=app)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=transport, follow_redirects=False,
                                         base_url="https://plus.chatshare.tv") as c:
                return await c.get("/")

    response = run(flow())
    assert response.status_code == 303
    target = response.headers["location"]
    assert target.startswith(config.settings.site_origin), f"弹到了 {target}"
    assert "/login" in target


def test_车变繁忙之后下次进入就换车(db, seed):
    """**这是在线上抓到的。** 试用挂载还在，而那辆车已经被判繁忙。

    解析席位时只读挂载记录、不问一句「这车现在还收不收他」，用户就被钉死在那里：
    每次进入都是「服务繁忙，请稍后重试」，而 `mount_trial` 里的换车逻辑写得很好，
    却永远走不到——因为 `resolve_seat` 在上面就返回了。

    换车这条路由 `mount_trial` 自己走（它按 `trial_accepts` 判断），
    所以这里的修法是**不要在它前面自作主张**。
    """
    stale = seed("a_plus000000000000001", plan="plus")
    fresh = seed("a_plus000000000000002", plan="plus")
    user = _user(db)
    with db.write() as conn:
        conn.execute(
            "INSERT INTO credit_entries(user_id, amount, source, expires_at, at)"
            " VALUES (?, 10, 'signup', ?, ?)", (user, clock.now() + clock.DAY, clock.now()))
        conn.execute(
            "INSERT INTO trial_mounts(user_id, account_id, state, mounted_at)"
            " VALUES (?, ?, 'active', ?)", (user, stale, clock.now()))
        conn.execute("UPDATE state_cards SET status='busy' WHERE account_id=?", (stale,))

    seat = run(entry.resolve_seat(db, user))

    assert seat.account_id == fresh, "换到还收人的那辆车"
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM trial_mounts WHERE user_id=? AND state='active'",
                            (user,)).fetchone()[0] == 1, "旧的挂载要结束，不能两份并存"


def test_免费车变繁忙之后下次进入也换车(db, seed):
    """同一个毛病在 Free 档上的样子：号下线了，挂载记录还在。"""
    stale = seed("a_free000000000000001", plan="free")
    fresh = seed("a_free000000000000002", plan="free")
    user = _user(db)
    with db.write() as conn:
        conn.execute(
            "INSERT INTO free_mounts(user_id, account_id, mounted_at) VALUES (?,?,?)",
            (user, stale, clock.now()))
        conn.execute("UPDATE state_cards SET status='busy' WHERE account_id=?", (stale,))

    seat = run(entry.resolve_seat(db, user))

    assert seat.account_id == fresh


def test_会话接口不能被页面兜底吃掉(db, seed):
    """**这是在线上抓到的，是「发消息没反应」的最后一环。**

    名单里写着 `api/auth/session` 本地合成、`ces/*` 本地吃掉，但聊天域只把
    `/backend-api/*` 和 `/backend-alt/*` 两条前缀交给接口处理器——`api/auth/session`
    没有这两个前缀，于是落到页面兜底，被当成页面拒掉。

    官方前端拿不到会话应答就认为「没登录」，**整页渲染成匿名态**：页面看着还在，
    发消息一点反应都没有（用户那一句显示了，助手那一条永远空白）。
    所以这条测试盯的不是「返回 200」，是「它走到了接口那条路」。
    """
    import httpx
    from chatshare.site import routes_chat as rc

    account = seed("a_free000000000000009", plan="free")
    user = _user(db)
    with db.write() as conn:
        conn.execute(
            "INSERT INTO free_mounts(user_id, account_id, mounted_at) VALUES (?,?,?)",
            (user, account, clock.now()))

    app = rc.create_chat_app(db=db)
    sid, _expires = run(session.create(db, user))

    async def flow():
        transport = httpx.ASGITransport(app=app)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=transport, follow_redirects=False,
                                         base_url="https://plus.chatshare.tv",
                                         cookies={session.COOKIE_NAME: sid}) as c:
                return await c.get("/api/auth/session")

    response = run(flow())
    assert response.status_code == 200, f"走到页面兜底了：HTTP {response.status_code}"
    payload = response.json()
    assert payload["accessToken"] == ""
    assert payload["sessionToken"] == ""
