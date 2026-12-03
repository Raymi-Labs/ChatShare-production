"""诊断日志的规则层测试（方案 7.5、7.6）。

按「这一层存在的理由」来写，不按代码分支来写。它存在的理由有三条，每条都对应下面
一整组测试：

  1. 报障时要查得到 —— 包括**跨轮转文件**（旧系统只查当前文件，然后得出「没有错误」
     的结论，用户上午的事故下午就查不到了）。
  2. 日志里不许出现凭据 —— 旧系统的使用记录表里存过完整的上游登录凭据。
  3. 写日志不占请求流水线 —— 事件先入内存队列，落盘是后台的事。

另有一条**搬迁测试**：发送结局原来写在主库的永久表 ``health_events`` 里，现在只在
诊断层。这条要是红了，说明两个家又被混回去了（方案 7.5）。
"""
import asyncio
import dataclasses
import pathlib

import pytest

from chatshare import clock
from chatshare.diagnostics import pipeline as pipeline_module
from chatshare.diagnostics.budget import MB, Budget
from chatshare.diagnostics.pipeline import Pipeline
from chatshare.diagnostics.store import (PROBLEM_OUTCOMES, SEND_OUTCOMES, SUMMARY, Event,
                                         RequestRow, Store, day, dropped_line, encode, leak_in)
from chatshare.errors import Denied
from chatshare.mirror import chat

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent / "chatshare"

FIXED = 1_790_000_000
DAY = clock.DAY


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "logs", retain_days=7)


@pytest.fixture
def journal(tmp_path):
    """把进程级管道换成临时目录。

    测试不能写进生产的日志目录（``LOG_DIR``），也要能立刻读到结果，所以换掉它，
    用完还原成 None（下一次 ``current()`` 会按 config 重建）。
    """
    pipe = Pipeline(Store(tmp_path / "logs", retain_days=7), Budget(daily_bytes=64 * MB))
    pipeline_module.use(pipe)
    yield pipe
    pipeline_module.use(None)


def turn(at=FIXED, user="u_1", account="a_1", outcome="succeeded", **kw):
    return Event(kind="turn", at=at, user_id=user, account_id=account, feature="chat",
                 outcome=outcome, **kw)


def write(store, events, *, level="full", sampled=False):
    """直接落盘，绕过管道：查询类测试不关心排队。"""
    for event in events:
        store.append_many([encode(dataclasses.replace(event, level=level, sampled=sampled))],
                          at=event.at)


# ---------------------------------------------------------------- 结局的口径


def test_六种结局的口径与发送链路字面一致():
    """两边各自维护一份字符串，迟早会漂移；这里把它钉住（设计 3.5）。

    「进行中」不是落库的取值，是「还没有落任何结局」这件事本身，所以它不在这份名单里。
    """
    assert set(SEND_OUTCOMES) == set(chat.ENDINGS)
    assert "in_progress" not in SEND_OUTCOMES


def test_只有失败和未知算故障():
    """「已离开」既不计分子也不计分母：用户正常关页也会让浏览器来不及上报，
    算成故障会让告警天天误报，然后大家就不看它了（设计 7.4）。"""
    assert PROBLEM_OUTCOMES == {"failed", "unknown"}
    assert "left" not in PROBLEM_OUTCOMES
    assert "cancelled" not in PROBLEM_OUTCOMES
    assert "succeeded" not in PROBLEM_OUTCOMES


def test_行结构与报障查询的协议一致():
    """``ops/admin.py`` 的 ``RequestLog`` 要的是这个形状。

    诊断层**不 import ops**（依赖只能往下走），所以两边的字段一致只能靠测试守。
    """
    from chatshare.ops.admin import RequestRow as AdminRow

    assert [field.name for field in dataclasses.fields(RequestRow)] == \
        [field.name for field in dataclasses.fields(AdminRow)]


# ---------------------------------------------------------------- 查询：跨轮转文件


def test_按用户查得到跨轮转文件的记录(store):
    """**跨轮转文件**：报障的那一条在昨天的文件里，今天也必须查得到。

    旧系统的坑就是只查当前那个文件，然后得出「没有错误」的结论。
    """
    yesterday = FIXED - DAY
    write(store, [turn(yesterday, request_id="r_old"), turn(FIXED, request_id="r_new")])

    found = store.recent("u_1", limit=10)

    assert [row.request_id for row in found] == ["r_new", "r_old"]  # 新的在前
    assert found[1].at == yesterday


def test_只查当天的文件会漏掉报障的那一条(store):
    """把「只查当前文件」的错法写出来，免得以后有人图快改成那样。"""
    write(store, [turn(FIXED - DAY, request_id="r_old"), turn(FIXED, request_id="r_new")])

    today_only = store.path_for(FIXED).read_text()

    assert "r_new" in today_only
    assert "r_old" not in today_only  # 只读今天的文件就是查不到
    assert len({row.request_id for row in store.recent("u_1", limit=10)}) == 2


def test_查询只返回这个用户自己的(store):
    write(store, [turn(FIXED, user="u_1", turn_id="t_a"), turn(FIXED, user="u_2", turn_id="t_b")])

    assert [row.request_id for row in store.recent("u_1", limit=10)] == ["t_a"]


def test_同一秒内的多条也要新的在前(store):
    """一次 flush 出来的几条往往同一秒，「新的在前」在秒内也要成立。"""
    write(store, [turn(FIXED, request_id="r_first"), turn(FIXED, request_id="r_second")])

    assert [row.request_id for row in store.recent("u_1", limit=5)] == ["r_second", "r_first"]


def test_请求号查得到人(store):
    """用户从使用记录里复制的就是这串编号，管理员要能一把查到人。"""
    write(store, [turn(FIXED, user="u_1", turn_id="t_abc", request_id="r_abc")])

    assert store.owner_of("r_abc") == "u_1"       # 请求号
    assert store.owner_of("t_abc") == "u_1"       # 发送号（用户复制的多半是它）
    assert store.owner_of("r_nope") is None       # 查不到就说查不到


def test_按号查询按时间倒序(store):
    """第 7 章那个「同一个号 10 分钟内失败+未知超过 50%」的信号靠它聚合。"""
    write(store, [turn(FIXED - 60, account="a_1", outcome="failed"),
                  turn(FIXED, account="a_1", outcome="unknown"),
                  turn(FIXED, account="a_2", outcome="failed")])

    found = store.by_account("a_1")

    assert [event.outcome for event in found] == ["unknown", "failed"]


# ---------------------------------------------------------------- 7 天清理


def test_超期文件被清掉保留期内的留着(store):
    for offset in range(9):  # 今天往前数九天，九个文件
        write(store, [turn(FIXED - offset * DAY, request_id=f"r_{offset}")])

    removed = store.prune(at=FIXED)

    assert removed == 2                      # 第 8、9 天前的两个
    assert store.retained_days() == 7
    assert store.owner_of("r_6") == "u_1"    # 最旧的那个还在（第 7 天）
    assert store.owner_of("r_7") is None     # 超出保留期的查不到了


def test_清理不碰业务库(store, db):
    """日志再大也不能挤掉账本（方案 7.5）：诊断层没有业务表的连接，压根碰不到它。"""
    with db.write() as conn:
        conn.execute("INSERT INTO users(user_id, email, password_hash, created_at)"
                     " VALUES ('u_keep','a@b.c','x',?)", (FIXED,))
    write(store, [turn(FIXED - 9 * DAY)])

    store.prune(at=FIXED)

    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1


# ---------------------------------------------------------------- 覆盖范围与丢弃计数


def test_覆盖范围写明时间段和丢了多少(store):
    """「看不到日志」和「没有故障」是两件事，查询结果必须把两者分开（方案 7.6 约束三）。"""
    write(store, [turn(FIXED - 5 * DAY, request_id="r_old"), turn(FIXED, request_id="r_new")])
    store.append_many([dropped_line(at=FIXED, counts={"dropped": 17, "sampled": 3,
                                                      "trimmed": 2})], at=FIXED)

    covered = store.coverage()

    assert covered.files == 2
    assert covered.oldest == FIXED - 5 * DAY
    assert covered.newest == FIXED
    assert covered.dropped == 17
    assert covered.sampled == 3
    assert covered.trimmed == 2


def test_没有丢弃时计数是零(store):
    write(store, [turn(FIXED)])

    assert store.dropped_counts() == {}
    assert store.coverage().dropped == 0


# ---------------------------------------------------------------- 不许存凭据


@pytest.mark.parametrize("text,label", [
    ("accessToken=eyJhbGciOi", "凭据字段带值"),
    ('"session_token": "abc123"', "凭据字段带值"),
    ("Cookie: __Secure-next-auth.session-token=abc", "凭据字段带值"),
    ("password_hash=deadbeef", "凭据字段带值"),
    ("Authorization: Bearer xyz", "凭据字段带值"),
    ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature", "JWT"),
    ("https://chatgpt.com/backend-api/x?a=1&b=2", "带参数的完整网址"),
])
def test_凭据一类的东西会被认出来(text, label):
    assert leak_in(text) == label


@pytest.mark.parametrize("text", [
    "用户取消",
    "上游 429，冷却 15 分钟",
    "cookie 过期了",       # 说的是这件事，不是那个值
    "token 刷新成功",
    "",
])
def test_正常的一句话不会被误判(text):
    """检查的是「名字后面跟着值」，不是词本身——否则正常的日志会被拦掉。"""
    assert leak_in(text) is None


def test_带凭据的事件落不了盘():
    """这是写入口的闸门：宁可丢这一条并计数，也不让它进日志。"""
    event = turn(FIXED, outcome="failed", detail="上游失败 sessionToken=abc123")

    with pytest.raises(Denied, match="凭据"):
        encode(event)


def test_异常信息里不带凭据():
    """把凭据写进异常信息，等于换个地方泄漏一次。"""
    with pytest.raises(Denied) as caught:
        encode(turn(FIXED, outcome="failed", detail="sessionToken=super-secret-value"))

    assert "super-secret-value" not in str(caught.value)


def test_摘要里带凭据的事件根本不会被序列化(store):
    """摘要级别不带 detail（正常请求只记摘要），所以凭据连落盘的机会都没有。"""
    event = turn(FIXED, detail="sessionToken=abc123")

    line = encode(dataclasses.replace(event, level=SUMMARY))

    assert "abc123" not in line


def test_发送链路上的事件也要过这道闸门(journal):
    """生产者不自己检查凭据，检查在写入口——所以任何调用方都绕不过去。"""
    journal.emit(turn(FIXED, outcome="failed", detail="access_token=leak-me"))

    assert journal.stats().rejected == 1
    assert journal.stats().dropped == 1
    assert run(journal.flush()) == 0
    assert journal.store.recent("u_1", limit=5) == []


# ---------------------------------------------------------------- 不占请求流水线


def test_提交只在内存排队落盘是后台的事(store):
    """方案 6.5：写盘要么批量、要么丢线程，**不许在请求路径上同步写文件**。"""
    pipe = Pipeline(store, Budget(daily_bytes=64 * MB))

    async def scenario():
        pipe.emit(turn(FIXED, user="u_1"))
        # emit 回来了，磁盘上还什么都没有——请求路径不等文件
        assert not store.path_for(FIXED).exists()
        assert pipe.pending() == 1
        await pipe.flush()
        assert pipe.pending() == 0

    run(scenario())

    assert len(store.recent("u_1", limit=5)) == 1


def test_攒批写一次不是一个事件写一次(store):
    """一次 flush 只做一次写入：忙的时候这是「不占流水线」的另一半。"""
    # 采样门槛调高，排除「丢了多少」那张附注的干扰：这里只看事件本身写了几次。
    pipe = Pipeline(store, Budget(daily_bytes=64 * MB, sample_after=10_000))
    writes = []
    original = store.append_many

    def counting(lines, *, at):
        writes.append(len(lines))
        return original(lines, at=at)

    store.append_many = counting

    async def scenario():
        for index in range(50):
            pipe.emit(turn(FIXED, turn_id=f"t_{index}"))
        await pipe.flush()

    run(scenario())

    assert writes == [50]


def test_队列满了丢最不重要的并且计数(store):
    """丢摘要、留失败：真出事的时候，日志里不能只剩流水账。"""
    pipe = Pipeline(store, Budget(daily_bytes=64 * MB), queue_max=4)

    async def scenario():
        pipe.emit(turn(FIXED, outcome="failed", turn_id="t_fail"))
        for index in range(4):
            pipe.emit(turn(FIXED, turn_id=f"t_{index}"))
        await pipe.flush()

    run(scenario())

    assert pipe.stats().dropped == 1
    remaining = {event.turn_id for event in store.by_account("a_1")}
    assert "t_fail" in remaining            # 失败的那条没被丢
    assert len(remaining) == 4              # 队列上限就是 4


def test_队列满了也不会阻塞调用方(store):
    """emit 是同步的：队列满了只是丢东西，不会让请求路径等锁或等磁盘。"""
    pipe = Pipeline(store, Budget(daily_bytes=64 * MB), queue_max=2)

    async def scenario():
        for index in range(500):
            pipe.emit(turn(FIXED, turn_id=f"t_{index}"))

    run(scenario())

    assert pipe.pending() == 2
    assert pipe.stats().dropped == 498


def test_落盘失败也要计数(store):
    """方案 7.6 约束三：入队、丢弃、落盘失败都要计数。"""
    pipe = Pipeline(store, Budget(daily_bytes=64 * MB))

    def broken(lines, *, at):
        raise OSError("磁盘满了")

    store.append_many = broken

    async def scenario():
        pipe.emit(turn(FIXED))
        await pipe.flush()

    run(scenario())

    assert pipe.stats().write_failures >= 1


# ---------------------------------------------------------------- 与发送链路接上


def _send(turn_id):
    return chat.Send(user_id="u_1", owner_id="u_1", account_id="a_1", turn_id=turn_id)


def test_发送结局落在诊断日志里(journal):
    """从 ``chat.report_outcome`` 进去，从诊断层读出来。"""

    async def scenario():
        chat.report_outcome(_send("t_turn1"),
                            chat.Report("failed", detail="空回复", status=200), FIXED)
        await journal.flush()

    run(scenario())

    row = journal.store.recent("u_1", limit=5)[0]

    assert row.outcome == "failed"
    assert row.reason == "空回复"
    assert row.feature == "chat"
    assert journal.store.owner_of("t_turn1") == "u_1"


def test_发送结局不再写进永久表():
    """**这条是这次搬迁的守门测试。**

    ``health_events`` 在主库里、永久保留；发送结局是 7 天的录像（方案 7.5）。
    两个保留期不同，就不能放一张表——回归了这里就红。
    """
    text = (ROOT / "mirror" / "chat.py").read_text()

    # 注释里提到 health_events 是应该的（说明为什么搬走）；这里查的是**写没写**。
    assert "INSERT INTO health_events" not in text


def test_已离开与未知分得开(journal):
    """用户正常关页（已离开）和真卡住（未知）必须能分开数，否则告警会被淹没。"""

    async def scenario():
        chat.report_outcome(_send("t_left"), chat.Report("left"), FIXED)
        chat.report_outcome(_send("t_unknown"), chat.Report("unknown"), FIXED)
        await journal.flush()

    run(scenario())

    outcomes = [row.outcome for row in journal.store.recent("u_1", limit=5)]

    assert set(outcomes) == {"left", "unknown"}


def test_失败原因与扣次说明都留得住(journal):
    """管理后台报障查询显示的是 ``reason``，而 ``detail`` 只在失败级别才有。

    所以「为什么失败」必须进 ``reason``（摘要级别也留得住），
    附件送达数这类补充才放 ``detail``。
    """

    async def scenario():
        chat.report_outcome(_send("t_up"),
                            chat.Report("failed", detail="回复中断", uploads=2), FIXED)
        chat.report_outcome(_send("t_note"), chat.Report("succeeded"), FIXED,
                            "扣次失败：余额不足")
        await journal.flush()

    run(scenario())

    reasons = " | ".join(row.reason for row in journal.store.recent("u_1", limit=5))

    # 断言用**包含**而不是集合精确匹配：`reason` 里除了失败原因还会带上附件数
    # （见 `chat.report_outcome`——要点必须写进 reason，因为预算会把一般的
    # 成功发送降级成摘要，而摘要只丢 detail、留 reason）。
    assert "回复中断" in reasons
    assert "扣次失败：余额不足" in reasons
    # 附件数也要在 reason 里：它正是核对「扣次按送达计」要用的那个数，
    # 而成功是常态、成功就会被降级——只放 detail 等于绝大多数情况下看不到它。
    assert "uploads=2" in reasons


# ---------------------------------------------------------------- 落盘形状


def test_摘要级别不写_detail(store):
    """正常请求只记摘要（方案 7.6 约束二的第一条）：一行、字段精简。"""
    write(store, [turn(FIXED, detail="很长的正文摘要")], level=SUMMARY)

    line = store.path_for(FIXED).read_text()

    assert '"level":"summary"' in line
    assert "很长的正文摘要" not in line


def test_失败级别带_detail(store):
    write(store, [turn(FIXED, outcome="failed", detail="上游 429")])

    assert "上游 429" in store.path_for(FIXED).read_text()


def test_一天一个文件(store):
    """一天一个文件是「跨轮转文件查得到」的前提，也是 7 天清理的粒度。"""
    write(store, [turn(FIXED), turn(FIXED + DAY)])

    assert day(FIXED) != day(FIXED + DAY)
    assert [path.name for path in store.files()] == [
        f"events-{day(FIXED)}.jsonl", f"events-{day(FIXED + DAY)}.jsonl"]
