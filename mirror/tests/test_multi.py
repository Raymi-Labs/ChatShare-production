"""More than one upstream account, and the things that must not be shared.

Every suite before this one ran on a single account, which is why several rules
that are obviously right were also obviously untestable: with one account there
is nothing to mix up. Two accounts make the questions real, and these are the
ones that matter:

  * a conversation claimed by `seat-1` on one account must not appear to `seat-1`
    on another — the seat *number* is the same, and that is exactly the trap;
  * a release on one car must not sign anybody out on another;
  * each request must carry its own account's credentials, not whichever one was
    built first;
  * a pass for an account the pool does not have is refused, not served by
    somebody else's car.
"""
from __future__ import annotations

import time
from dataclasses import replace

import pytest
import pytest_asyncio

from mirror import entry, reader, seats
from mirror.accounts import Account, CarpoolAccounts, StaticAccounts
from mirror.app import create_app
from mirror.config import Settings, load_settings
from mirror.pool import Pool
from tests.conftest import ACCOUNT, _serve, as_seat
from tests.fake_upstream import NEW_CONVERSATION_ID, OUR_COOKIE, FakeUpstream

OTHER = "acc-other"

# The shared key this suite's app signs passes with and accepts releases under.
KEY = "test-key"
LIST = "/backend-api/conversations?offset=0&limit=28&order=updated"


def seat(name: str, account: str = ACCOUNT) -> dict[str, str]:
    """Headers for one seat on one account, signed with this suite's key."""
    return as_seat(name, secret=KEY, account=account)


async def _ids(response) -> list[str]:
    return [item["id"] for item in response.json()["items"]]


def _account(account_id: str, cookie: str, seats_count: int = 3) -> Account:
    return Account(
        account_id=account_id,
        plan="plus",
        cookies={"__Secure-next-auth.session-token": cookie},
        user_agent="MirrorTest/1.0",
        originator="chatgpt.com",
        access_token=f"token-{account_id}",
        seats=seats_count,
    )


@pytest_asyncio.fixture
async def two(tmp_path):
    """An app with two accounts in the pool, each with its own credentials."""
    upstream = FakeUpstream()
    await upstream.start()
    settings = Settings(
        upstream_origin=upstream.origin,
        proxy=None,
        cookies={},
        user_agent="MirrorTest/1.0",
        originator="chatgpt.com",
        access_token="",
        plan_type="plus",
        sandbox_origin=upstream.origin,
        # Two ledgers on disk, so the release tests can look at the files.
        state_dir=str(tmp_path),
        # The release route only exists when a carpool site is configured —
        # absent rather than permissive, so a missing key cannot open it.
        control_origin="http://carpool.invalid",
        control_key=KEY,
    )
    pool = Pool(settings, StaticAccounts([
        _account(ACCOUNT, OUR_COOKIE),
        _account(OTHER, "another-accounts-session"),
    ]))
    pool._sync = None  # Static transport fixture: no business authority.
    app = create_app(pool)
    # Keep synthetic authority/key settings for route and signature tests, but
    # never send background telemetry to a non-existent external authority.
    # Only this static fixture opts out; production and Reporter tests do not.
    app.state.event_reporter.settings = replace(settings, control_origin='')
    async with _serve(app) as (base, port):
        yield base, pool, upstream
    await pool.aclose()
    await upstream.stop()


# ---------------------------------------------------------------- 归属按号分开


async def test_the_same_seat_number_on_two_accounts_is_two_people(two):
    """**这一条是整份文件存在的理由。**

    席位号是按号作用域的：两个号都有自己的 `seat-1`。所以「这条对话属于
    seat-1」这句话在多个号之后是不完整的，而账本如果只记席位号，
    另一个号上的 seat-1 就会看到它——两个陌生人共用一辆车，静默地。
    """
    base, _, _ = two
    async with _serve_client() as client:
        mine = await client.post(f"{base}/backend-api/f/conversation", json={},
                                 headers=seat("seat-1"))
        assert mine.status_code == 200

        assert await _ids(await client.get(f"{base}{LIST}",
                                           headers=seat("seat-1"))) \
            == [NEW_CONVERSATION_ID]
        theirs = await client.get(f"{base}{LIST}",
                                  headers=seat("seat-1", OTHER))
        assert await _ids(theirs) == [], "另一个号上的 seat-1 看到了不属于它的对话"


async def test_each_request_carries_its_own_accounts_credentials(two):
    """两个号各有各的 cookie 罐和令牌。

    这条抓的是「进程里只有一个 Gate」那种写法——它会把第一个建好的号的
    凭据发给所有人，而症状是「有的人一刷新就变回别人的号」，只在两个号
    同时有人用时才出现。
    """
    base, _, upstream = two
    async with _serve_client() as client:
        await client.get(f"{base}{LIST}", headers=seat("seat-1"))
        await client.get(f"{base}{LIST}", headers=seat("seat-1", OTHER))

    cookies = [seen.headers.get("cookie", "") for seen in upstream.seen
               if seen.target.startswith("/backend-api/conversations")]
    assert any(OUR_COOKIE in cookie for cookie in cookies)
    assert any("another-accounts-session" in cookie for cookie in cookies), \
        "第二个号没有用自己的凭据出去"


async def test_the_list_cache_never_crosses_accounts(two):
    """侧栏那份缓存是按 URL + 身份存的。

    两个号上的 `seat-1` 是两个人，而它们的 URL 一模一样、席位号也一模一样。
    键里少一个账号，后一个问的人就会拿到前一个的侧栏——正是这套隔离
    要防的那件事，从「为了让它更快」的那个功能里进来。
    """
    base, _, _ = two
    async with _serve_client() as client:
        await client.post(f"{base}/backend-api/f/conversation", json={},
                          headers=seat("seat-1"))
        mine = await client.get(f"{base}{LIST}", headers=seat("seat-1"))
        theirs = await client.get(f"{base}{LIST}", headers=seat("seat-1", OTHER))
    assert await _ids(mine) == [NEW_CONVERSATION_ID]
    assert await _ids(theirs) == []


# ---------------------------------------------------------------- 放座只放一个号


async def test_a_release_on_one_account_leaves_the_other_alone(two):
    """席位号在每个号上都存在，所以「放座」必须说清是哪个号上的。

    只说 `seat-1` 的后果有两种，两种都很坏：清错号（另一个号上那位无辜的
    乘客侧栏当场变空），或者哪个都不清（新买家看到陌生人的对话）。
    """
    base, pool, _ = two
    async with _serve_client() as client:
        theirs = await client.get(
            f"{base}{LIST}", headers=seat("seat-1", OTHER))
        assert theirs.status_code == 200

        released = await client.post(f"{base}/{entry.RELEASE_PATH}",
                                     json={"account_id": ACCOUNT, "seat": "seat-1"},
                                     headers={"x-mirror-internal-key": KEY})
        assert released.status_code == 200

        # 另一个号上的 seat-1 还在。
        still = await client.get(
            f"{base}{LIST}", headers=seat("seat-1", OTHER))
        assert still.status_code == 200, "放座清错了号"
    assert pool.ledger(ACCOUNT).released_at("seat-1") > 0
    assert pool.ledger(OTHER).released_at("seat-1") == 0


def test_a_release_retires_a_pass_on_its_own_account_only():
    """同一件事，在门票那一层：`read_pass` 查的是**票里那个号**的释放时间。

    查一张全局的释放表也能过大多数测试——只有两个号都在用、其中一个换过人
    的时候才看得出来，而那时另一个号上的乘客被莫名其妙地登出了。
    """
    key = seats.pass_key("k")
    account_book, other_book = seats.SeatBook(""), seats.SeatBook("")
    mine, _ = seats.issue_pass(key, ACCOUNT, "seat-1", time.time() + 3600)
    theirs, _ = seats.issue_pass(key, OTHER, "seat-1", time.time() + 3600)

    account_book.evict("seat-1")
    books = {ACCOUNT: account_book, OTHER: other_book}
    assert seats.read_pass(key, mine, books.__getitem__) is None
    assert seats.read_pass(key, theirs, books.__getitem__) is not None


# ---------------------------------------------------------------- 池子里没有的号


async def test_a_pass_for_an_account_outside_the_pool_is_refused(two):
    """不是「随便找一个号顶上」，而是拒掉。

    顶上去的后果是这位乘客坐到一辆他没买的车上看别人的对话列表——
    比一个 401 坏得多，而 401 是前端已经会处理的那个答案。
    """
    base, _, upstream = two
    before = len(upstream.seen)
    async with _serve_client() as client:
        answer = await client.get(f"{base}{LIST}", headers=seat("seat-1", "acc-ghost"))
    assert answer.status_code == 401
    assert len(upstream.seen) == before, "跨号的请求到达上游了"


async def test_entering_a_pool_we_cannot_serve_is_refused(two, monkeypatch):
    """`/enter` 也不能发一张用不了的票。

    发出去的后果是：乘客被送到聊天页，在那里被拒——那读起来是「聊天坏了」，
    而不是「那辆车没了」。所以门口就答完。
    """
    base, pool, _ = two
    monkeypatch.setattr(pool, "_workers", {})

    async def no_such_account(account_id):
        return None
    monkeypatch.setattr(pool.accounts, "get", no_such_account)

    # A stub carpool that vouches for a seat on an account the pool lacks.
    import json as _json

    async def asgi(scope, receive, send):
        if scope["type"] != "http":
            return
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        payload = _json.dumps({"user_id": "u", "account_id": "acc-ghost",
                               "seat": "seat-1", "ends_at": time.time() + 3600})
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": payload.encode()})

    from tests.conftest import _serve as serve
    async with serve(asgi) as (control_origin, _):
        settings = pool.template
        from dataclasses import replace
        served = Pool(replace(settings, control_origin=control_origin, control_key="k"),
                      pool.accounts)
        async with _serve(create_app(served)) as (mirror_base, _):
            async with _serve_client() as client:
                landed = await client.get(f"{mirror_base}/{entry.PATH}?t=tkt",
                                          allow_redirects=False)
        await served.aclose()
    assert landed.status_code == 400
    assert seats.COOKIE not in landed.headers.get("set-cookie", ""), "发了张用不了的票"


# ---------------------------------------------------------------- 每一套


async def test_one_connection_per_account_not_one_per_process(two):
    """两个号 = 两套连接。共用一个 `Gate` 就是共用一个 cookie 罐，
    而两个号的 cookie 会互相覆盖——先是「有时变成别人的号」，然后是被封。"""
    _, pool, _ = two
    mine = await pool.worker(ACCOUNT)
    theirs = await pool.worker(OTHER)
    assert mine is not None and theirs is not None
    assert mine.gate is not theirs.gate
    assert mine.ledger is not theirs.ledger
    # 同一个号问两次拿到的还是同一套，不是每次新建一个罐子。
    assert (await pool.worker(ACCOUNT)).gate is mine.gate


async def test_the_allowance_is_split_by_the_accounts_own_cap(two):
    """额度按几份分是**这辆车**的属性，随号走。

    一个常量（原来的 `len(SEATS)`）在两个号车型不一样时就是错的：3 人车上
    按 5 份分，每人拿到的比该拿的少，而少的那部分谁也用不上。
    """
    _, pool, _ = two
    assert (await pool.worker(ACCOUNT)).quota._seats == 3
    assert (await pool.worker(OTHER)).quota._seats == 3

    from mirror.accounts import Account, StaticAccounts
    from dataclasses import replace
    settings = replace(pool.template, state_dir="")
    pool5 = Pool(settings, StaticAccounts([replace(_account(ACCOUNT, OUR_COOKIE), seats=5)]))
    pool5._sync = None
    assert (await pool5.worker(ACCOUNT)).quota._seats == 5
    await pool5.aclose()


# ---------------------------------------------------------------- 登记表


@pytest_asyncio.fixture
async def carpool_accounts():
    """A fake carpool that answers the credentials call, and counts the asks."""
    seen: list[str] = []

    class Stub:
        payload: dict = {"account_id": ACCOUNT, "tier": "plus", "plan": "plus",
                         "seats": 5, "version": 1, "jar": {"c": "1"},
                         "session_token_v2": "sess", "access_token": "tok",
                         "user_agent": "UA", "originator": "chatgpt.com",
                         "proxy": "", "fingerprint": ""}
        status = 200

        async def app(self, scope, receive, send):
            # uvicorn sends a lifespan scope through the same callable; it is
            # not a request and must not be counted as one.
            if scope["type"] != "http":
                return
            body = b""
            while True:
                message = await receive()
                body += message.get("body", b"")
                if not message.get("more_body"):
                    break
            import json
            seen.append(json.loads(body or b"{}").get("account_id", ""))
            payload = json.dumps(self.payload).encode()
            await send({"type": "http.response.start", "status": self.status,
                        "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": payload})

    stub = Stub()

    async def asgi(scope, receive, send):
        await stub.app(scope, receive, send)

    async with _serve(asgi) as (origin, _):
        yield stub, seen, origin


async def test_credentials_are_cached_and_refetched_when_the_version_moves(carpool_accounts):
    """每个请求都问一次业务站，是把一次本地查询变成一次跨进程往返。"""
    stub, seen, origin = carpool_accounts
    registry = CarpoolAccounts(origin, "key")
    first = await registry.get(ACCOUNT)
    assert first is not None and first.seats == 5
    assert len(seen) == 1

    again = await registry.get(ACCOUNT)
    assert again is first and len(seen) == 1, "TTL 内又问了一次"

    # 号被重新采过：版本变了，取新的那一份。
    stub.payload = dict(stub.payload, version=2, access_token="tok2")
    registry._cache[ACCOUNT] = (first, time.monotonic() - 10_000)
    moved = await registry.get(ACCOUNT)
    assert moved is not None and moved.version == 2 and moved.access_token == "tok2"
    await registry.aclose()


async def test_an_account_taken_out_of_the_pool_is_dropped(carpool_accounts):
    """404 是「这个号已经下线了」，而它正是我们想让下线生效的那条路：
    缓存要丢掉，不是继续用。"""
    stub, _, origin = carpool_accounts
    registry = CarpoolAccounts(origin, "key")
    assert await registry.get(ACCOUNT) is not None

    stub.status = 404
    registry._cache[ACCOUNT] = (await registry.get(ACCOUNT) or registry._cache[ACCOUNT][0],
                                time.monotonic() - 10_000)
    assert await registry.get(ACCOUNT) is None
    await registry.aclose()


async def test_a_network_blip_keeps_the_copy(carpool_accounts):
    """一次抖动不该把所有正在聊天的人踢下线——那比「晚几分钟知道号下线了」坏。"""
    stub, _, origin = carpool_accounts
    registry = CarpoolAccounts(origin, "key")
    first = await registry.get(ACCOUNT)
    assert first is not None

    registry._origin = "http://127.0.0.1:1"          # 没人监听
    registry._cache[ACCOUNT] = (first, time.monotonic() - 301)
    assert await registry.get(ACCOUNT) is first
    registry._cache[ACCOUNT] = (first, time.monotonic() - 10_000)
    from mirror.accounts import AccountSourceUnavailable
    with pytest.raises(AccountSourceUnavailable):
        await registry.get(ACCOUNT)
    await registry.aclose()


# ---------------------------------------------------------------- 配置


def test_no_credentials_and_no_carpool_is_an_error_at_boot(monkeypatch, tmp_path):
    """两种都没有时**启动就报**，不是跑起来但谁也进不去。

    后者会在第一个乘客点「进入聊天」的时候才出现，而那时它看起来像聊天坏了。
    """
    monkeypatch.delenv("MIRROR_CONTROL", raising=False)
    monkeypatch.setenv("MIRROR_CREDS", str(tmp_path / "nope.json"))
    with pytest.raises(FileNotFoundError):
        load_settings()


def test_a_carpool_without_a_credentials_file_is_the_pool_shape(monkeypatch, tmp_path):
    """多号形态：进程自己没有凭据，号一个个从业务站取。"""
    monkeypatch.setenv("MIRROR_CONTROL", "http://carpool:8900")
    monkeypatch.setenv("MIRROR_CONTROL_KEY", "k")
    monkeypatch.setenv("MIRROR_CREDS", str(tmp_path / "nope.json"))
    settings = load_settings()
    assert settings.cookies == {} and settings.control_ready


# ---------------------------------------------------------------- 小工具


class _serve_client:
    """A bare client that carries whatever headers each call passes."""

    def __init__(self) -> None:
        from curl_cffi.requests import AsyncSession
        self._session = AsyncSession()

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, *exc):
        await self._session.close()


async def test_the_sandbox_goes_out_without_an_account_session(two):
    """深研究沙箱是上游的一个独立应用，跑在 `<label>.<我们的域名>` 上。

    席位 cookie 到不了那个主机（它是另一个名字），所以「当前是哪个号」
    在那里根本无从谈起——而 `outbound_headers` 会无条件带上罐子。
    多号之后那件事就不再是「随手带上」，而是「随手带上某一个号的整包 cookie，
    送给一个第三方主机」。所以它走的是没有凭据的那条连接。
    """
    base, _, upstream = two
    before = len(upstream.seen)
    async with _serve_client() as client:
        # 一个沙箱主机名：不是我们配置的那个 origin，所以 route_of 归它为沙箱。
        await client.get(f"{base}/sandbox/index.html",
                         headers={"Host": "connector-openai-deep-research.chat.example",
                                  **seat("seat-1")})
    sandbox_calls = upstream.seen[before:]
    assert sandbox_calls, "沙箱请求没有到达上游"
    for seen in sandbox_calls:
        assert OUR_COOKIE not in seen.headers.get("cookie", ""), "沙箱拿到了号的会话"
        assert "another-accounts-session" not in seen.headers.get("cookie", "")
        assert not seen.headers.get("authorization"), "沙箱拿到了真令牌"


async def test_a_cookie_upstream_refreshes_is_adopted_without_a_reharvest(two):
    """上游每次刷新会话 cookie 都会 `Set-Cookie`，而**采纳它**是不要重新采集的前提。

    采纳发生在连接自己的罐子里，而罐子是**跟着号走的、并且活过请求的**。
    「每个请求新建一套」的写法看起来只是慢一点，实际后果是：上游刚刷新的
    那个 cookie 下一跳就丢了，于是我们拿着一份越来越旧的凭据出网——
    直到某一次它彻底过期，而这个症状是「所有人都被登出」，不是「某个请求慢了」。
    """
    base, _, upstream = two
    async with _serve_client() as client:
        # `/` 会让上游设一个新的 session cookie（`fake_upstream` 里写死的 `fresh`）。
        await client.get(f"{base}/", headers=seat("seat-1"))
        later = await client.get(f"{base}/backend-api/conversations", headers=seat("seat-1"))
    assert later.status_code == 200
    cookies = [seen.headers.get("cookie", "") for seen in upstream.seen
               if seen.target.startswith("/backend-api/conversations")]
    assert any("=fresh" in cookie for cookie in cookies), \
        "上游刷新的 cookie 没有被采纳"


async def test_the_public_connection_carries_no_credentials_even_when_the_template_has_them(tmp_path):
    """模板在单号形态下是带着凭据的（`load_settings` 从凭据文件读那一份）。

    池子形态下模板本该没有凭据，但同一个进程里那份文件可能还在——而公共连接
    服务的是第三方主机（runner 的 CDN、深研究沙箱）。所以清凭据这件事发生在
    **构造公共连接的那一刻**，而不是指望配置正确。
    """
    upstream = FakeUpstream()
    await upstream.start()
    settings = Settings(
        upstream_origin=upstream.origin, proxy=None,
        # 一份「忘了挪走」的凭据。
        cookies={"__Secure-next-auth.session-token": OUR_COOKIE},
        user_agent="MirrorTest/1.0", originator="chatgpt.com",
        access_token="a-real-looking-token", account_id=ACCOUNT,
        plan_type="plus", sandbox_origin=upstream.origin,
    )
    pool = Pool(settings, StaticAccounts([_account(ACCOUNT, OUR_COOKIE)]))
    pool._sync = None  # Static transport fixture: no business authority.
    async with _serve(create_app(pool)) as (base, _):
        async with _serve_client() as client:
            await client.get(f"{base}/sandbox/index.html",
                             headers={"Host": "connector-openai-deep-research.chat.example"})
    await pool.aclose()
    await upstream.stop()

    assert upstream.seen, "沙箱请求没有到达上游"
    for seen in upstream.seen:
        assert not seen.headers.get("cookie"), "公共连接带着号的会话出网了"
        assert not seen.headers.get("authorization"), "公共连接带着真令牌出网了"


def test_both_ways_credentials_arrive_assemble_the_same_cookies(monkeypatch, tmp_path):
    """一份凭据有两个入口：单号机器的凭据文件，和池子的按号回答。

    **它们漂移过一次**，而症状很隐蔽：池子那条路只取了 cookie 罐、没取会话令牌，
    于是镜像只带着一个 `oai-did` 出网，上游把**每一个页面**都渲染成未登录的
    （不是报错，是「请登录」的首页）。所以这里钉的不是「两边都非空」，
    而是**两边一模一样**——同一份记录，两条路拼出来的 cookie 必须逐字相同。
    """
    import json
    from mirror.accounts import Account
    from mirror.config import SESSION_COOKIE, load_settings

    record = {
        "account_id": "acc-1", "plan_type": "plus", "user_agent": "UA/1",
        "originator": "chatgpt.com", "access_token": "tok",
        "session_token_v2": "sess-aaaa|||bbbb", "jar": {"oai-did": "d"},
    }
    path = tmp_path / "creds.json"
    path.write_text(json.dumps(record))
    monkeypatch.setenv("MIRROR_CREDS", str(path))
    monkeypatch.delenv("MIRROR_CONTROL", raising=False)
    from_file = load_settings().cookies
    from_pool = Account.from_json(record).cookies

    assert from_pool == from_file
    # 具体到那个必须出现的名字：JWE 大于 4KB 时 NextAuth 会按 `.<i>` 拆开，
    # 整段塞进裸名字里是一段上游读不了的令牌。
    assert f"{SESSION_COOKIE}.0" in from_pool and f"{SESSION_COOKIE}.1" in from_pool
    assert from_pool["oai-did"] == "d"


async def test_the_accounts_fingerprint_reaches_the_connection(two):
    """两个号从同一台机器出去，如果 TLS 指纹和 UA 都一样，上游可以把它们认成同一个人。

    认出来之后，一个号出事会带走另一个——而这一层是**唯一**能把它们分开的地方之一。
    值由运营给（它必须匹配采集凭据时那个浏览器），所以它从池子的记录里来；
    这里钉的是「它真的走到了连接上」，而不是「字段被存下来了」。
    """
    from dataclasses import replace
    _, pool, _ = two
    plain = await pool.worker(ACCOUNT)
    assert plain.gate.settings.fingerprint == ""

    from mirror.accounts import Account, StaticAccounts
    settings = replace(pool.template, state_dir="")
    marked = Pool(settings, StaticAccounts([
        replace(_account(ACCOUNT, OUR_COOKIE), fingerprint="chrome124")]))
    marked._sync = None
    worker = await marked.worker(ACCOUNT)
    assert worker.gate.settings.fingerprint == "chrome124"
    await marked.aclose()


def test_every_tier_the_pool_can_hold_has_a_policy():
    """池子里的号只能是 free/plus/pro（`accounts.tier` 的 CHECK），而策略表里
    少一行**不会报错**——`for_plan` 会退回最保守的那一行。于是一个 Pro 号上的
    乘客静默地少了深研究和上传，而这个症状读起来是「功能坏了」，不是「表里缺一行」。
    """
    from mirror.policy import PLANS
    assert set(PLANS) == {"free", "plus", "pro"}
    assert PLANS["pro"].plan == "pro"
    # Plus 有的，Pro 都得有——两边不是「差不多」，是同一个集合。
    assert PLANS["pro"].reads == PLANS["plus"].reads
    assert PLANS["pro"].writes == PLANS["plus"].writes


class _Registry:
    """A registry whose answer can be changed under the pool's feet."""

    def __init__(self, account):
        self.account = account
        self.asks = 0

    async def get(self, account_id):
        self.asks += 1
        return self.account if account_id == (self.account.account_id if self.account else "") else None

    async def aclose(self):
        return None


async def test_an_account_that_leaves_the_pool_stops_being_served(tmp_path):
    """「把号下线」必须在**不重启**的情况下生效。

    实测的坑：一个已经建好的 `Worker` 会被一直用下去，而登记表的 TTL 只在
    「建一个新的时候」被看到。于是运营把号下线、界面显示下线了，
    而聊天那边照旧用它——**这类「看起来生效了」的失败最难查**。
    """
    from dataclasses import replace
    account = _account(ACCOUNT, OUR_COOKIE)
    registry = _Registry(account)
    settings = replace(_settings_for_tests(tmp_path), state_dir=str(tmp_path))
    pool = Pool(settings, registry)

    first = await pool.worker(ACCOUNT)
    assert first is not None
    assert await pool.worker(ACCOUNT) is first, "同一个号应该复用同一套"

    registry.account = None                      # 下线了
    assert await pool.worker(ACCOUNT) is None, "下线之后还在服务"
    assert await pool.worker(ACCOUNT) is None
    await pool.aclose()


async def test_a_new_credential_version_rebuilds_the_connection(tmp_path):
    """号被重新采过（新版本）时要换一套，而不是继续用旧的凭据。

    症状和上一条相反方向：不换的话，运营重新采了凭据、界面上是新的，
    而出网用的还是旧的——一个已经失效的会话会一直用到重启。
    """
    from dataclasses import replace
    account = _account(ACCOUNT, OUR_COOKIE)
    registry = _Registry(account)
    settings = replace(_settings_for_tests(tmp_path), state_dir=str(tmp_path))
    pool = Pool(settings, registry)

    first = await pool.worker(ACCOUNT)
    assert first is not None and first.version == 0

    registry.account = replace(account, version=2, cookies={"fresh": "1"})
    second = await pool.worker(ACCOUNT)
    assert second is not None and second is not first
    assert second.version == 2
    assert second.gate.jar.snapshot() == {"fresh": "1"}, "换了凭据却没换 cookie 罐"
    await pool.aclose()


async def test_a_new_binding_version_rebuilds_the_connection(tmp_path):
    """凭据没换、服务配置变了（补档案/换代理）也要重建。

    业务站给老号补客户端档案时不动凭据版本；镜像只看 `version` 的话，档案
    永远到不了出网请求和页面垫片里——库里是新的，线上是旧的。
    """
    from dataclasses import replace
    account = _account(ACCOUNT, OUR_COOKIE)
    registry = _Registry(account)
    settings = replace(_settings_for_tests(tmp_path), state_dir=str(tmp_path))
    pool = Pool(settings, registry)

    first = await pool.worker(ACCOUNT)
    assert first is not None and first.binding_version == 0

    registry.account = replace(account, binding_version=1)
    second = await pool.worker(ACCOUNT)
    assert second is not None and second is not first
    assert second.version == first.version, "凭据没换"
    assert second.binding_version == 1
    await pool.aclose()


def _settings_for_tests(tmp_path):
    from mirror.config import Settings
    return Settings(upstream_origin="http://127.0.0.1:1", proxy=None, cookies={},
                    user_agent="T", originator="chatgpt.com")


# ---------------------------------------------------------------- 读旧对话的正文


async def test_读正文要密钥(two):
    """`/__chatshare/transcript` 是**内部**接口：没有共享密钥就是 403。

    它读的是正文，所以「谁能调它」必须钉住——浏览器调不到它（没有那把钥匙），
    只有业务站能。
    """
    base, _, _ = two
    async with _serve_client() as client:
        no_key = await client.post(f"{base}/{reader.PATH}",
                                   json={"account_id": ACCOUNT, "seat": "seat-1",
                                         "conv_id": NEW_CONVERSATION_ID})
        assert no_key.status_code == 403, "没有密钥就该被挡"


async def test_镜像不替业务站重新判一遍归属(two):
    """**镜像不查归属，这是量出来的，不是省事。**

    换号时业务站通知镜像「放座」，而那次通知的目的正是让镜像忘掉那个席位上的
    内容——所以台账里**已经没有了**。镜像于是分不清「被清掉了」和「从来不是你的」，
    两次都会答 403，而只读历史那一条路就永远走不通（真机上就是这么撞上的）。

    权威记录在业务站（`conversations.user_id`，换号后仍在），镜像那份只是缓存。
    归属只在**一个**地方判：业务站的 `/history/<id>`（别人的对话在那里当它不存在，
    见 `tests/test_web.py`）。
    """
    base, pool, _ = two
    async with _serve_client() as client:
        # 故意不认领：台账里没有这条。镜像照样去取，因为判归属不是它的事。
        answer = await client.post(
            f"{base}/{reader.PATH}",
            json={"account_id": ACCOUNT, "seat": "seat-1",
                  "conv_id": NEW_CONVERSATION_ID},
            headers={"x-mirror-internal-key": KEY})
        assert answer.status_code == 200, answer.text
        assert [m["text"] for m in answer.json()["messages"]]
