"""发送链路的规则层测试。

按「哪种结局会出什么错」来写，不按代码分支来写：这一层存在的理由就是
「每一次发送都必须有一个结局」，所以每个测试都在问同一件事——
**这一次发送最后的结局是什么，账扣对了没有，号的健康有没有被写错。**
"""
import asyncio
import json

import pytest

from chatshare import clock
from chatshare.commerce import credits
from chatshare.errors import Denied, NotFound
from chatshare.mirror import chat, files
from chatshare.upstream.gate import Gate

FIXED = 1_790_000_000
DAY = 86400


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def make_user(db):
    def _make(user_id="u_test00000000000001", email="user@example.com"):
        with db.write() as conn:
            conn.execute(
                "INSERT INTO users(user_id, email, password_hash, created_at) VALUES (?,?,?,?)",
                (user_id, email, "x", FIXED))
        return user_id
    return _make


@pytest.fixture
def give_credits(db):
    def _give(user_id, amount=10):
        with db.write() as conn:
            credits.grant_on(conn, user_id=user_id, amount=amount, source=credits.SIGNUP,
                             ref="", now=FIXED, expires_at=FIXED + 7 * DAY)
    return _give


@pytest.fixture
def paid_seat(db):
    """给一个用户开一张生效中的月票并让他坐在某个号上。"""
    def _seat(user_id, account_id, entitlement_id="e_test00000000000001"):
        with db.write() as conn:
            conn.execute(
                "INSERT INTO entitlements(entitlement_id, user_id, tier, vehicle, starts_at,"
                " ends_at, created_at) VALUES (?,?,'plus',5,?,?,?)",
                (entitlement_id, user_id, FIXED, FIXED + 30 * DAY, FIXED))
            conn.execute(
                "INSERT INTO seats(entitlement_id, account_id, state, reason, assigned_at)"
                " VALUES (?,?,'active','assign',?)", (entitlement_id, account_id, FIXED))
        return entitlement_id
    return _seat


def send(user_id, account_id, turn_id="t_test00000000000001", **kw):
    return chat.Send(user_id=user_id, owner_id=user_id, account_id=account_id,
                     turn_id=turn_id, **kw)


def card(db, account_id):
    with db.read() as conn:
        row = conn.execute("SELECT status, cooldown_until FROM state_cards WHERE account_id=?",
                           (account_id,)).fetchone()
    return row["status"], row["cooldown_until"]


@pytest.fixture(autouse=True)
def journal(tmp_path):
    """把诊断日志指到临时目录。

    **发送结局现在写在这里，不在主库的 `health_events` 里。** 结局是「录像」不是
    「账本」（方案 7.5）：7 天前那一次发送的细节查不到不影响任何人，而留在永久表里
    每一次聊天都会在账本上留一行、且永远不会被清理。两个保留期不同，就不该放一张表。
    """
    from chatshare.diagnostics import pipeline, store

    pipe = pipeline.build(store=store.Store(tmp_path / "logs", retain_days=7))
    pipeline.use(pipe)
    yield pipe
    pipeline.use(None)


def events(db, account_id, kind="send"):
    """一次发送的结局。

    `kind="send"` 读诊断日志（新的家）；其余 kind 读主库——那是**闸口**自己那一行，
    它没搬（闸口按结局更新状态卡，那条账留在账本里是对的）。两个家各自的入口
    在这里显式分开，不混着读。
    """
    if kind != "send":
        with db.read() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT verdict, detail FROM health_events WHERE account_id=? AND kind=? ORDER BY id",
                (account_id, kind)).fetchall()]

    from chatshare.diagnostics import pipeline
    pipe = pipeline.current()
    run(pipe.flush())
    # `by_account` 是新的在前，测试断言的是时间顺序，所以倒过来。
    # 断言请用 `reason`：预算会把一般的成功发送降级成摘要，**摘要只丢 detail、
    # 留 reason**（`diagnostics/budget.py`）。用 detail 断言的测试会在成功路径上红。
    return [{"verdict": event.outcome, "detail": event.detail,
             "reason": event.reason, "at": event.at,
             # 发送编号有自己的字段，不再拼在 detail 里——它是用户报障时
             # 从「使用记录」复制的那串编号，要能单独查（`owner_of`）。
             "turn_id": event.turn_id}
            for event in reversed(pipe.store.by_account(account_id))]


def balance(db, user_id):
    return run(credits.balance(db, user_id, now=clock.now()))


# ---------------------------------------------------------------- 准入

def test_余额为零时开单被拒且不占并发名额(db, seed, make_user):
    """不许「先发出去了再说」。这也是不让用户白等一次完整生成的唯一时机。"""
    account = seed()
    user = make_user()
    gate = Gate(db)

    with pytest.raises(Denied):
        run(chat.open_attempt(db, gate, send(user, account)))
    assert gate.counters.user_generates(user, account) == 0

    # 名额没被占掉，充了次数就能发
    with db.write() as conn:
        credits.grant_on(conn, user_id=user, amount=1, source=credits.SIGNUP, ref="",
                         now=FIXED, expires_at=FIXED + 7 * DAY)
    attempt = run(chat.open_attempt(db, gate, send(user, account)))
    run(attempt.lease.release(chat.gate_outcome(chat.Report("succeeded"))))


def test_同一用户第三条生成被闸口挡下(db, seed, make_user, give_credits):
    """每用户每号最多 2 条（PRD Q55）。Cooling 原样抛出，用户看到的是几点可以再试。"""
    account = seed()
    user = make_user()
    give_credits(user)
    gate = Gate(db)
    held = [run(chat.open_attempt(db, gate, send(user, account, f"t_held{i}"))) for i in range(2)]

    from chatshare.errors import Cooling
    with pytest.raises(Cooling):
        run(chat.open_attempt(db, gate, send(user, account, "t_third")))

    # 结算一条之后就腾出名额：进行中只是「还没结算」，不是永久占位
    run(chat.settle(db, held[0], chat.Report("succeeded")))
    again = run(chat.open_attempt(db, gate, send(user, account, "t_again")))
    run(chat.settle(db, again, chat.Report("succeeded")))


def test_进行中的两条不被当成结局(db, seed, make_user, give_credits):
    """开单不结算：闸口那边的名额还占着，也没有任何结局行——
    「一直显示运输中」的包裹就是靠这个差异看出来的。"""
    account = seed()
    user = make_user()
    give_credits(user)
    gate = Gate(db)
    attempt = run(chat.open_attempt(db, gate, send(user, account)))

    assert events(db, account) == []
    assert gate.counters.user_generates(user, account) == 1
    assert not attempt.lease._released


def test_深度研究不占那两条并发(db, seed, make_user, give_credits):
    """PRD Q55：「深度研究另算，不占这 2 条」。"""
    account = seed()
    user = make_user()
    give_credits(user, 10)
    gate = Gate(db)
    for i in range(2):
        run(chat.open_attempt(db, gate, send(user, account, f"t_chat{i}")))

    research = run(chat.open_attempt(db, gate, send(user, account, "t_research",
                                                   kind="research")))

    assert research.lease.kind == "research"
    assert gate.counters.user_generates(user, account) == 2


# ---------------------------------------------------------------- 扣次

def test_成功扣一次(db, seed, make_user, give_credits):
    account = seed()
    user = make_user()
    give_credits(user, 10)
    gate = Gate(db)
    attempt = run(chat.open_attempt(db, gate, send(user, account)))
    before = balance(db, user)

    result = run(chat.settle(db, attempt, chat.Report("succeeded")))

    assert result.charged and result.remaining == before - 1
    assert balance(db, user) == before - 1


def test_同一次发送重复结算只扣一次(db, seed, make_user, give_credits):
    """turn_id 是扣次的主键。页面重试上报、网络重复投递都不该多扣。"""
    account = seed()
    user = make_user()
    give_credits(user, 10)
    gate = Gate(db)
    attempt = run(chat.open_attempt(db, gate, send(user, account)))
    before = balance(db, user)

    run(chat.settle(db, attempt, chat.Report("succeeded")))
    again = run(chat.open_attempt(db, gate, send(user, account, "t_same")))
    run(chat.settle(db, again, chat.Report("succeeded")))

    assert balance(db, user) == before - 2  # 两次不同的发送，各扣一次

    # 同一 turn_id 再结算一次（重放）不再扣
    replay = run(chat.open_attempt(db, gate, send(user, account, "t_same")))
    run(chat.settle(db, replay, chat.Report("succeeded")))
    assert balance(db, user) == before - 2


@pytest.mark.parametrize("ending", ["failed", "cancelled", "left", "unknown"])
def test_没有成功就不扣次(db, seed, make_user, give_credits, ending):
    """失败不扣（PRD 06）。人工取消、关页面、超时都不该花掉用户的一次。"""
    account = seed()
    user = make_user()
    give_credits(user, 10)
    gate = Gate(db)
    attempt = run(chat.open_attempt(db, gate, send(user, account)))
    before = balance(db, user)

    result = run(chat.settle(db, attempt, chat.Report(ending)))

    assert not result.charged
    assert balance(db, user) == before


def test_付费席位用户不扣体验次数(db, seed, make_user, give_credits, paid_seat):
    """付费用户用的是号上的额度，余额留着（PRD 06）。"""
    account = seed()
    user = make_user()
    give_credits(user, 10)
    paid_seat(user, account)
    gate = Gate(db)
    attempt = run(chat.open_attempt(db, gate, send(user, account)))

    result = run(chat.settle(db, attempt, chat.Report("succeeded")))

    assert not result.charged
    assert balance(db, user) == 10


def test_Free号上的回复不扣次(db, seed, make_user):
    """1 次 = 1 条成功的 Plus 回复。Free 号上的回复不算，所以免费用户不会被挡住。"""
    account = seed(plan="free")
    user = make_user()
    gate = Gate(db)
    attempt = run(chat.open_attempt(db, gate, send(user, account)))

    result = run(chat.settle(db, attempt, chat.Report("succeeded")))

    assert not result.charged
    assert balance(db, user) == 0


def test_余额被另一条生成先扣走时据实记下(db, seed, make_user, give_credits):
    """两条并发生成（闸口允许）同时结束，最后一条扣不到。

    回复已经交给用户了，收不回来，所以不补扣、不报错，把事实写进结局行。
    """
    account = seed()
    user = make_user()
    give_credits(user, 1)
    gate = Gate(db)
    first = run(chat.open_attempt(db, gate, send(user, account, "t_a")))
    second = run(chat.open_attempt(db, gate, send(user, account, "t_b")))

    run(chat.settle(db, first, chat.Report("succeeded")))
    result = run(chat.settle(db, second, chat.Report("succeeded")))

    assert not result.charged
    assert balance(db, user) == 0
    assert "扣次失败" in events(db, account)[-1]["reason"]


# ---------------------------------------------------------------- 结局落库

@pytest.mark.parametrize("ending,verdict", [
    ("succeeded", "succeeded"),
    ("failed", "failed"),
    ("cancelled", "cancelled"),
    ("left", "left"),
    ("unknown", "unknown"),
])
def test_五种终局各落一条自己的结局行(db, seed, make_user, give_credits, ending, verdict):
    """六种结局里除「进行中」以外的五种。少一种，第 7 章的信号就算不出来。"""
    account = seed()
    user = make_user()
    give_credits(user, 10)
    gate = Gate(db)
    attempt = run(chat.open_attempt(db, gate, send(user, account)))

    run(chat.settle(db, attempt, chat.Report(ending, detail="测试")))

    rows = events(db, account)
    assert len(rows) == 1
    assert rows[0]["verdict"] == verdict
    assert rows[0]["turn_id"] == "t_test00000000000001"


def test_已离开不改号的健康(db, seed, make_user, give_credits):
    """用户关页面是正常行为。把它记成故障或未知，告警会被正常行为淹没。"""
    account = seed()
    user = make_user()
    give_credits(user, 10)
    gate = Gate(db)
    attempt = run(chat.open_attempt(db, gate, send(user, account)))

    run(chat.settle(db, attempt, chat.Report("left", detail="页面已关闭")))

    assert card(db, account) == ("normal", 0)
    assert events(db, account)[0]["verdict"] == "left"


def test_已离开与未知能分开(db, seed, make_user, give_credits):
    """两种都「没有结局」，但一种不计入故障、一种是真卡住。分开是这一层的意义所在。"""
    account = seed()
    user = make_user()
    give_credits(user, 10)
    gate = Gate(db)
    left = run(chat.settle(db, run(chat.open_attempt(db, gate, send(user, account, "t_left"))),
                           chat.Report("left")))
    unknown = run(chat.settle(
        db, run(chat.open_attempt(db, gate, send(user, account, "t_unknown"))),
        chat.Report("unknown", detail="60 秒没有输出")))

    assert left.ending == "left" and unknown.ending == "unknown"
    assert [row["verdict"] for row in events(db, account)] == ["left", "unknown"]


def test_空回复算明确失败但不判这个号故障(db, seed, make_user, give_credits):
    """上游回了 200 却没有文字：这一次没成，不是这个号病了。
    判成 429 会把一个好号冷却掉。"""
    account = seed()
    user = make_user()
    give_credits(user, 10)
    gate = Gate(db)
    attempt = run(chat.open_attempt(db, gate, send(user, account)))

    run(chat.settle(db, attempt, chat.Report("failed", detail="空回复", status=200)))

    assert card(db, account) == ("normal", 0)
    assert events(db, account, kind="generate")[-1]["verdict"] == "upstream_error"


def test_上游429记成这个号被限流(db, seed, make_user, give_credits):
    """浏览器看到 429 = 用户当场发不出话，闸口要按生成类给短的升级时限。"""
    account = seed()
    user = make_user()
    give_credits(user, 10)
    gate = Gate(db)
    attempt = run(chat.open_attempt(db, gate, send(user, account)))

    run(chat.settle(db, attempt, chat.Report("failed", detail="限流", status=429,
                                             retry_after=300)))

    status, cooldown_until = card(db, account)
    assert status == "busy" and cooldown_until > clock.now()
    assert events(db, account, kind="generate")[-1]["verdict"] == "rate_limited"


def test_带附件的发送记下送达的附件数(db, seed, make_user, give_credits):
    """扣次口径是「文件送达上游」那一次，不是「用户点了附件」——
    只上传不发送的那一次，上游读数不动（V2-image-upload-quota.md）。"""
    account = seed()
    user = make_user()
    give_credits(user, 10)
    gate = Gate(db)
    attempt = run(chat.open_attempt(db, gate, send(user, account)))

    run(chat.settle(db, attempt, chat.Report("succeeded", uploads=1)))

    assert "uploads=1" in events(db, account)[0]["reason"]


# ---------------------------------------------------------------- 浏览器上报结局

def test_浏览器上报的结局驱动结算(db, seed, make_user, give_credits):
    """注入脚本 POST backend-api/chatshare/turn-outcome。
    判定以浏览器看到的为准——服务端「连接正常结束」不算（PRD 10）。"""
    account = seed()
    user = make_user()
    give_credits(user, 10)
    gate = Gate(db)
    run(chat.open_attempt(db, gate, send(user, account)))
    before = balance(db, user)

    result = run(chat.record_outcome(
        db, user, json.dumps({"turn_id": "t_test00000000000001", "outcome": "succeeded",
                              "detail": "页面显示出文字"}).encode()))

    assert result == {"recorded": True, "ending": "succeeded", "charged": True,
                      "remaining": before - 1}
    assert balance(db, user) == before - 1
    assert events(db, account)[0]["verdict"] == "succeeded"


def test_同一个turn上报两次只结算一次(db, seed, make_user, give_credits):
    """页面切走又会触发一次 pagehide，beacon 可能到两次。"""
    account = seed()
    user = make_user()
    give_credits(user, 10)
    gate = Gate(db)
    run(chat.open_attempt(db, gate, send(user, account)))
    body = json.dumps({"turn_id": "t_test00000000000001", "outcome": "left"}).encode()
    first = run(chat.record_outcome(db, user, body))
    second = run(chat.record_outcome(db, user, body))

    assert first["recorded"] and not second["recorded"]
    assert len(events(db, account)) == 1
    assert balance(db, user) == 10


def test_上报里的结局必须在名单里(db, seed, make_user, give_credits):
    """浏览器是不可信输入。乱报的结局不许改写任何状态，这次生成还留在进行中。"""
    account = seed()
    user = make_user()
    give_credits(user, 10)
    gate = Gate(db)
    attempt = run(chat.open_attempt(db, gate, send(user, account)))

    result = run(chat.record_outcome(db, user, json.dumps(
        {"turn_id": "t_test00000000000001", "outcome": "看起来成功了"}).encode()))

    assert result["recorded"] is False
    assert events(db, account) == []
    assert not attempt.lease._released
    assert balance(db, user) == 10


def test_不能替别人的生成上报结局(db, seed, make_user, give_credits):
    """别人的和不存在，对外表现必须一样——否则编号能被拿来试探。"""
    account = seed()
    owner = make_user()
    other = make_user("u_other00000000000001", "other@example.com")
    give_credits(owner, 10)
    gate = Gate(db)
    run(chat.open_attempt(db, gate, send(owner, account)))

    with pytest.raises(NotFound):
        run(chat.record_outcome(db, other, json.dumps(
            {"turn_id": "t_test00000000000001", "outcome": "failed"}).encode()))


def test_空上报体不改动任何状态(db, seed, make_user, give_credits):
    account = seed()
    user = make_user()
    give_credits(user, 10)
    gate = Gate(db)
    run(chat.open_attempt(db, gate, send(user, account)))

    assert run(chat.record_outcome(db, user, b""))["recorded"] is False
    assert events(db, account) == []


@pytest.mark.parametrize("payload", [
    {"turn_id": "t_x", "outcome": []},          # 结局不是字符串
    {"outcome": "succeeded"},                   # 没有编号
    {"turn_id": "x" * 65, "outcome": "succeeded"},
    {"turn_id": 123, "outcome": "succeeded"},
])
def test_形状不对的上报不改动任何状态(db, seed, make_user, give_credits, payload):
    account = seed()
    user = make_user()
    give_credits(user, 10)
    gate = Gate(db)
    run(chat.open_attempt(db, gate, send(user, account)))

    assert run(chat.record_outcome(db, user, json.dumps(payload).encode()))["recorded"] is False
    assert events(db, account) == []
    assert balance(db, user) == 10


# ---------------------------------------------------------------- 生成出来的文件

def test_成功时登记生成出来的文件(db, seed, make_user, give_credits):
    """上游的下载地址只认账号、不认人：不登记，这张图对同车所有人可见。"""
    account = seed()
    user = make_user()
    give_credits(user, 10)
    gate = Gate(db)
    attempt = run(chat.open_attempt(db, gate, send(user, account)))

    result = run(chat.settle(db, attempt, chat.Report(
        "succeeded", file_ids=("file-abc123", "file-def456"))))

    assert result.files == 2
    owned = run(files.assert_owned(db, user, "file-abc123"))
    assert owned.account_id == account


def test_登记过就能取没登记过取不到(db, seed, make_user, give_credits):
    account = seed()
    user = make_user()
    give_credits(user, 10)
    gate = Gate(db)
    attempt = run(chat.open_attempt(db, gate, send(user, account)))
    run(chat.settle(db, attempt, chat.Report("succeeded", file_ids=("file-mine",))))

    assert run(files.assert_owned(db, user, "file-mine")).upstream_id == "file-mine"
    with pytest.raises(NotFound):
        run(files.assert_owned(db, user, "file-someone-else"))


def test_用户取消也要登记已生成的文件(db, seed, make_user, give_credits):
    """图已经生成在上游了。取消只说明这次回复没要，文件该归属谁还是归属谁。"""
    account = seed()
    user = make_user()
    give_credits(user, 10)
    gate = Gate(db)
    attempt = run(chat.open_attempt(db, gate, send(user, account)))

    run(chat.settle(db, attempt, chat.Report("cancelled", file_ids=("file-img",))))

    assert run(files.assert_owned(db, user, "file-img")).upstream_id == "file-img"


# ---------------------------------------------------------------- 响应里的文件编号

def test_从响应里取出文件编号():
    """图片走 asset_pointer（带 scheme），附件与工具产出走数组。"""
    payload = {
        "message": {
            "content": {"parts": [
                {"content_type": "image_asset_pointer",
                 "asset_pointer": "file-service://file-AAAA"},
                "普通文字",
            ]},
            "metadata": {"attachments": [{"id": "file-BBBB", "name": "报告.pdf"}]},
        },
        "tool_outputs": [{"files": [{"id": "file-CCCC"}]}],
        "conversation_id": "68e1a2b3-4c5d-6e7f-8a9b-0c1d2e3f4a5b",
    }
    assert chat.file_ids_in(payload) == ("file-AAAA", "file-BBBB", "file-CCCC")


def test_模型与对话的编号不会被当成文件():
    """`id` 到处都在用。只有列出的那几种容器里的编号才是文件，全收会把模型编号
    也登记成文件（于是任何人拿模型编号就能过归属校验）。"""
    payload = {
        "model": {"id": "gpt-5-2"},
        "conversation": {"id": "68e1a2b3-4c5d-6e7f-8a9b-0c1d2e3f4a5b"},
        "message": {"id": "msg-1", "metadata": {"selected_sources": [{"id": "src-1"}]}},
    }
    assert chat.file_ids_in(payload) == ()


def test_同一个文件编号只登记一次():
    payload = {"file_id": "file-X",
               "a": {"asset_pointer": "sediment://file-X"},
               "b": {"files": [{"id": "file-X"}]}}
    assert chat.file_ids_in(payload) == ("file-X",)
