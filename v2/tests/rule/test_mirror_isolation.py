"""历史台账、文件归属、WebSocket 引用、注入脚本的规则层测试。

这四块的共同点是「共享账号上的东西必须归属到人」——和 2026-09-30 那次泄漏
是同一类问题，所以测试按「越权会怎么发生」写。
"""
import asyncio
import json

import pytest

from chatshare import clock, ids
from chatshare.errors import Denied, NotFound
from chatshare.mirror import files, history, inject, sockets


def run(coro):
    return asyncio.run(coro)


def _user(db, name="u_test0000000000000001"):
    with db.write() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users(user_id, email, password_hash, created_at)"
            " VALUES (?,?,?,?)",
            (name, f"{name}@example.com", "x", clock.now()),
        )
    return name


def _conversations(db, owner_id, account_id, n=1):
    items = [history.NewConversation(conv_id=f"conv-{i}", owner_id=owner_id,
                                     account_id=account_id, title=f"对话 {i}")
             for i in range(n)]
    run(history.record(db, items))
    return [i.conv_id for i in items]


# ---------------------------------------------------------------- 历史归属

def test_历史列表只读本站不访问上游(db, seed):
    """上游的列表是整号所有人的，转发出去等于把同车别人的对话标题列给用户。"""
    account = seed()
    user = _user(db)
    _conversations(db, user, account, 3)

    listed = run(history.list_for(db, user))
    assert len(listed) == 3
    assert all(i.mode == "writable" for i in listed)


def test_别人的对话打不开(db, seed):
    account = seed()
    alice, bob = _user(db, "u_alice00000000000001"), _user(db, "u_bob000000000000001")
    conv = _conversations(db, alice, account, 1)[0]

    with pytest.raises(NotFound):
        run(history.locate(db, conv, bob, current_account_id=account))


def test_不存在的对话与别人的对话表现一样(db, seed):
    """两种情形必须给出同一个错——否则编号能被拿来试探「有没有这条对话」。"""
    account = seed()
    alice, bob = _user(db, "u_alice00000000000001"), _user(db, "u_bob000000000000001")
    conv = _conversations(db, alice, account, 1)[0]

    with pytest.raises(NotFound) as mine:
        run(history.locate(db, conv, bob, current_account_id=account))
    with pytest.raises(NotFound) as absent:
        run(history.locate(db, "conv-does-not-exist", bob, current_account_id=account))
    assert str(mine.value) == str(absent.value)


def test_换过号的历史只读且带说明(db, seed):
    old = seed("a_old0000000000000001")
    new = seed("a_new0000000000000001")
    user = _user(db)
    conv = _conversations(db, user, old, 1)[0]

    ref = run(history.locate(db, conv, user, current_account_id=new))
    assert ref.mode == "readonly"
    assert ref.note, "必须给用户一句解释，不能只是打不开"


def test_号停用后历史打不开(db, seed):
    account = seed()
    user = _user(db)
    conv = _conversations(db, user, account, 1)[0]

    with db.write() as conn:
        conn.execute("UPDATE accounts SET status='disabled' WHERE account_id=?", (account,))

    ref = run(history.locate(db, conv, user, current_account_id=account))
    assert ref.mode == "unavailable"
    assert "无法再打开" in ref.note


def test_号停用时批量标记给出条数(db, seed):
    """这个数要出现在给用户的说明里：「你有 N 条历史无法再打开」。"""
    account = seed()
    user = _user(db)
    _conversations(db, user, account, 4)
    assert run(history.mark_unavailable(db, account)) == 4


def test_记历史不改归属(db, seed):
    """换号之后同一条对话仍属于同一个人，只是正文留在旧号上。
    改写归属会让他丢掉这条历史的入口。"""
    old = seed("a_old0000000000000001")
    user = _user(db)
    conv = _conversations(db, user, old, 1)[0]

    run(history.record(db, [history.NewConversation(
        conv_id=conv, owner_id=user, account_id="a_other00000000000001", title="改过的标题")]))

    ref = run(history.locate(db, conv, user, current_account_id=old))
    assert ref.account_id == old, "归属被改写了"
    assert ref.title == "改过的标题"


# ---------------------------------------------------------------- 文件归属

def test_上传句柄能换到真地址(db, seed):
    account = seed()
    user = _user(db)
    ticket = run(files.open_upload(db, user, account, "report.pdf"))
    run(files.attach_upstream(db, ticket.handle, user,
                              upstream_id="file-1", upload_url="https://up.example/signed"))

    url, acct = run(files.relay_target(db, ticket.handle, user))
    assert url == "https://up.example/signed"
    assert acct == account


def test_别人的句柄取不到(db, seed):
    account = seed()
    alice, bob = _user(db, "u_alice00000000000001"), _user(db, "u_bob000000000000001")
    ticket = run(files.open_upload(db, alice, account, "a.pdf"))
    run(files.attach_upstream(db, ticket.handle, alice,
                              upstream_id="file-1", upload_url="https://up.example/s"))

    with pytest.raises(NotFound):
        run(files.relay_target(db, ticket.handle, bob))


def test_过期句柄被拒(db, seed):
    account = seed()
    user = _user(db)
    ticket = run(files.open_upload(db, user, account, "a.pdf"))
    run(files.attach_upstream(db, ticket.handle, user,
                              upstream_id="file-1", upload_url="https://up.example/s"))

    with clock.frozen(clock.now() + files.UPLOAD_TTL + 1):
        with pytest.raises(Denied):
            run(files.relay_target(db, ticket.handle, user))


def test_没登记过的文件取不到(db, seed):
    """上游只认账号不认人，没登记就放行 = 把同车别人的文件给他。"""
    account = seed()
    user = _user(db)
    with pytest.raises(NotFound):
        run(files.assert_owned(db, user, "file-never-registered"))
    assert account  # 账号本身存在，仍然要拒


def test_生成的文件登记后本人才取得到(db, seed):
    account = seed()
    alice, bob = _user(db, "u_alice00000000000001"), _user(db, "u_bob000000000000001")
    assert run(files.register_generated(db, alice, account, ["img-1", "img-2"])) == 2

    ref = run(files.assert_owned(db, alice, "img-1"))
    assert ref.account_id == account

    with pytest.raises(NotFound):
        run(files.assert_owned(db, bob, "img-1"))


def test_重复登记同一个文件只留一行(db, seed):
    """生成响应会因为重试、断线重连被看两遍。"""
    account = seed()
    user = _user(db)
    assert run(files.register_generated(db, user, account, ["img-1"])) == 1
    assert run(files.register_generated(db, user, account, ["img-1"])) == 0

    with db.read() as conn:
        n = conn.execute("SELECT COUNT(*) FROM file_handles WHERE upstream_id='img-1'").fetchone()[0]
    assert n == 1


def test_过期的临时句柄被清掉(db, seed):
    account = seed()
    user = _user(db)
    ticket = run(files.open_upload(db, user, account, "a.pdf"))

    with clock.frozen(clock.now() + files.UPLOAD_TTL + 1):
        assert run(files.sweep_expired(db)) == 1
    with pytest.raises(NotFound):
        run(files.relay_target(db, ticket.handle, user))


# ---------------------------------------------------------------- 频道引用

# ---------------------------------------------------------------- 频道的服务端引用

UPSTREAM_WS = "wss://ws.chatgpt.com/backend-api/celsius/abc?verify=SECRET-TOKEN"


def _session_for(db, user):
    from chatshare.site import session
    sid, _ = run(session.create(db, user))
    return sid


def test_宣告出去的地址里没有上游的能力(db, seed):
    """浏览器唯一会看到的是本站地址。上游地址（含 verify token）只存在服务端——
    那是凭据，露出去等于把一条能连上游的能力交出去。"""
    user = _user(db)
    sid = _session_for(db, user)

    url = run(sockets.advertised_websocket_url(
        db, UPSTREAM_WS, sid=sid, owner_id=user, account_id="a_1",
        origin="https://plus.chatshare.tv"))

    assert url.startswith("wss://plus.chatshare.tv" + sockets.RELAY_PATH_PREFIX)
    assert "SECRET-TOKEN" not in url
    assert "chatgpt.com" not in url
    assert "/backend-api/celsius/abc" not in url


def test_引用能还原成上游地址(db, seed):
    user = _user(db)
    sid = _session_for(db, user)
    url = run(sockets.advertised_websocket_url(
        db, UPSTREAM_WS, sid=sid, owner_id=user, account_id="a_1",
        origin="https://plus.chatshare.tv"))
    reference = url.rsplit("/", 1)[-1]

    found = run(sockets.resolve(db, reference, sid=sid, origin="https://plus.chatshare.tv"))

    assert found is not None
    assert found.upstream_url == UPSTREAM_WS
    assert found.account_id == "a_1"


def test_别人的登录态用不了这个引用(db, seed):
    """引用绑定登录态：设备被下线之后，一个还没过期的引用也必须立刻失效——
    否则「下线这台设备」下线不了任何东西。"""
    user = _user(db)
    other = _user(db, "u_other0000000000001")
    sid = _session_for(db, user)
    url = run(sockets.advertised_websocket_url(
        db, UPSTREAM_WS, sid=sid, owner_id=user, account_id="a_1",
        origin="https://plus.chatshare.tv"))
    reference = url.rsplit("/", 1)[-1]

    assert run(sockets.resolve(db, reference, sid=_session_for(db, other),
                               origin="https://plus.chatshare.tv")) is None
    assert run(sockets.resolve(db, reference, sid=sid,
                               origin="https://pro.chatshare.tv")) is None
    assert run(sockets.resolve(db, "no-such-reference", sid=sid,
                               origin="https://plus.chatshare.tv")) is None


def test_会话被撤销之后引用立刻失效(db, seed):
    from chatshare.site import session
    user = _user(db)
    sid = _session_for(db, user)
    url = run(sockets.advertised_websocket_url(
        db, UPSTREAM_WS, sid=sid, owner_id=user, account_id="a_1",
        origin="https://plus.chatshare.tv"))
    reference = url.rsplit("/", 1)[-1]

    run(session.revoke(db, sid, "logout"))

    assert run(sockets.resolve(db, reference, sid=sid,
                               origin="https://plus.chatshare.tv")) is None


@pytest.mark.parametrize("bad", [
    "wss://evil.example/backend-api/celsius/abc",          # 换主机
    "wss://ws.chatgpt.com.attacker.test/x",                # 后缀伪装
    "ws://ws.chatgpt.com/x",                               # 明文
    "wss://user:pw@ws.chatgpt.com/x",                      # 地址里带凭据
    "wss://ws.chatgpt.com/x#frag",                         # fragment 不进请求
    "wss://ws.chatgpt.com\\@evil.example/x",             # 反斜杠：两个解析器不一致
    "https://ws.chatgpt.com/x",                            # scheme 不对
    "wss://ws.chatgpt.com",                                # 没有路径
    "wss://ws.chatgpt.com/" + "a" * 9000,                  # 超长
    "wss://ws.chatgpt.com/x\ny",                          # 控制字符
    "not a url", "", None, 12345,                          # 不是字符串
])
def test_不可信的上游地址一律拒绝(bad):
    """**这是 SSRF 防线，不是格式校验。** 没有它，一份被污染的上游响应就能让我们的
    服务器带着账号的出口和指纹去连任意主机——出网方向由我们控制，
    所以「谁决定去连哪里」必须只有这一个答案。

    逐条检查的理由见 `sockets.trusted_upstream_socket_url` 的注释。
    """
    assert sockets.trusted_upstream_socket_url(bad) is False


def test_可信的上游地址放行():
    assert sockets.trusted_upstream_socket_url(UPSTREAM_WS) is True


def test_不可信的地址不会在库里留下任何东西(db, seed):
    """**先过闸再签发，顺序不能换。** 先签发的话，一个被污染的上游响应
    会先在库里留下一行真地址，然后才被拒绝。"""
    from chatshare.errors import AccountUnavailable
    user = _user(db)
    sid = _session_for(db, user)

    with pytest.raises(AccountUnavailable):
        run(sockets.advertised_websocket_url(
            db, "wss://evil.example/x", sid=sid, owner_id=user, account_id="a_1",
            origin="https://plus.chatshare.tv"))

    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM socket_refs").fetchone()[0] == 0


def test_帧过滤清掉身份与凭据():
    frame = json.dumps({
        "type": "message",
        "user": {"email": "owner@example.com", "id": "user-real"},
        "accessToken": "leaked-token",
        "text": "正文不能动",
    })
    out = json.loads(sockets.filter_frame(frame, mode="scrub", identity={
        "id": "user-abc", "account_id": "workspace-abc",
        "email": "abc@mirror.invalid", "name": "ChatGPT"}))

    assert out["accessToken"] == ""
    assert out["user"]["email"] == "abc@mirror.invalid"
    assert out["user"]["id"] == "user-abc"
    assert out["text"] == "正文不能动"


def test_非JSON帧原样放行():
    """心跳和二进制帧不是 JSON，硬改会把它弄坏。"""
    assert sockets.filter_frame("ping", mode="scrub", identity={}) == "ping"
    assert sockets.filter_frame("", mode="scrub", identity={}) == ""


def test_独享不遮身份但仍清凭据():
    frame = json.dumps({"email": "owner@example.com", "sessionToken": "t"})
    out = json.loads(sockets.filter_frame(frame, mode="tokens_only", identity={}))
    assert out["email"] == "owner@example.com"
    assert out["sessionToken"] == ""


# ---------------------------------------------------------------- 注入脚本

def test_注入脚本插在body前():
    html = "<html><body><div>官方页面</div></body></html>"
    out = inject.inject(html, inject.policy_for(exclusive=False, tier="plus"))
    assert out.index("data-chatshare-inject") < out.index("</body>")
    assert "<div>官方页面</div>" in out


def test_没有body时追加到末尾():
    out = inject.inject("<html>x</html>", inject.policy_for(exclusive=True, tier="pro"))
    assert out.startswith("<html>x</html>")
    assert "data-chatshare-inject" in out


def test_配置里的尖括号被转义():
    """内容里出现 `</script>` 会把标签提前闭合，后面的脚本变成页面正文。"""
    policy = inject.PagePolicy(exclusive=False, tier="plus",
                               locked_reason="</script><img src=x>")
    tag = inject.script_tag(policy)
    body = tag[len("<script data-chatshare-inject>"):-len("</script>")]
    assert "</script>" not in body
    assert "<\\/script>" in body


def test_拼车档置灰拼车关闭的入口():
    policy = inject.policy_for(exclusive=False, tier="plus")
    assert "settings" in policy.locked_entries
    assert "projects" in policy.locked_entries
    assert policy.locked_reason, "必须给说明，不能只是「不给你」"


def test_独享档不置灰():
    """独享开放设置之后，官方那个「个性化」引导弹窗才能正常关闭。"""
    policy = inject.policy_for(exclusive=True, tier="pro")
    assert policy.locked_entries == ()


def test_只有六段注入():
    """清单是封闭的。加第七项之前先改方案。"""
    from chatshare.mirror.inject import _SCRIPT
    markers = [line for line in _SCRIPT.splitlines() if line.strip().startswith("// ---- ")]
    assert len(markers) == 6


def test_被删掉的注入没有回来():
    """清空本地存储、隐藏按钮、替换头像菜单、硬编码预加载——旧系统有，新系统不要。"""
    from chatshare.mirror.inject import _SCRIPT
    for banned in ("localStorage.clear", "sessionStorage.clear", "hidden = true"):
        assert banned not in _SCRIPT, banned
