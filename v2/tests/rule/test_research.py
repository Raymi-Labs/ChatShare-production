"""研究额度投影的规则层测试。

两件事要守住：
  1. **不能把整车的余量显示成某个人的余量**（旧系统踩过的坑：一半的乘客
     以为还有额度却用不了）。
  2. **试用不能占用已经分给付费席位的那部分**（PRD 06、第 4 章 4.2）。
"""
import asyncio

import pytest

from chatshare import clock
from chatshare.errors import NotFound
from chatshare.mirror import research

FIXED = 1_790_000_000
DAY = 86400
WINDOW = 30 * DAY


def run(coro):
    return asyncio.run(coro)


def init_payload(*buckets, reset_after=WINDOW):
    """`conversation/init` 响应里我们关心的那一段。"""
    return {"limits_progress": [
        {"feature_name": name, "remaining": remaining, "reset_after": reset_after}
        for name, remaining in buckets]}


def seat(index=0, seats=5, trial=False, occupied=None):
    """一个席位。

    `seats` 是**车的座位数**（份额的除数），`occupied` 是当前坐着的付费人数。
    默认满员——大多数用例关心的是「我这一个座位分到多少」，座位空不空不影响它。
    """
    return research.SeatInfo(index=index, seats=seats, trial=trial,
                             occupied=seats if occupied is None else occupied)


def users_ok(payload, *names):
    return all(name in research.buckets(payload) for name in names)


# ---------------------------------------------------------------- 切分

def test_二十五次分五席每席五次():
    """实测值：Plus 号上深度研究总量 25 次 / 30 天，从首次使用起算
    （quota-reality.md 第四节）。数字按 50 分会让一半的乘客用不了。"""
    payload = init_payload(("deep_research", 25))
    assert [research.project(payload, tier="plus", seat=seat(i), now=FIXED).remaining
            for i in range(5)] == [5, 5, 5, 5, 5]


def test_除不尽时余数轮转给前面的席位():
    """25 ÷ 4 有余数。余数不轮转，那一次谁也拿不到。"""
    payload = init_payload(("deep_research", 25))
    assert [research.project(payload, tier="plus", seat=seat(i, seats=4), now=FIXED).share
            for i in range(4)] == [7, 6, 6, 6]


def test_份额上限压过上游读数():
    """上游读数是整车的真剩余（含别人和我们看不到的外部消耗），比份额小就以它为准。"""
    payload = init_payload(("deep_research", 3))
    assert research.project(payload, tier="plus", seat=seat(0), now=FIXED).remaining == 3


def test_本席位已经用掉的次数要减掉():
    """只按份额显示，自己用掉的会重复算进来——「以为还有额度却用不了」正是这么来的。"""
    payload = init_payload(("deep_research", 21))
    quota = research.project(payload, tier="plus", seat=seat(0), used=4, now=FIXED)
    assert (quota.share, quota.remaining) == (5, 1)


def test_用掉的比份额还多时不出现负数():
    payload = init_payload(("deep_research", 20))
    assert research.project(payload, tier="plus", seat=seat(0), used=9, now=FIXED).remaining == 0


# ---------------------------------------------------------------- 试用

def test_试用不能占用付费席位的研究额度():
    """5 席正好把 25 次切完，车上没有未分配的部分，试用用户看到「暂不可用」。"""
    payload = init_payload(("deep_research", 25))
    quota = research.project(payload, tier="plus", seat=seat(0, trial=True), now=FIXED)
    assert quota.remaining == 0
    assert quota.note == "深度研究暂不可用"


def test_车上没有付费席位时试用可以用未分配的部分():
    """福利号上没有付费乘客（付费席位数是 0），25 次都没分配出去。"""
    payload = init_payload(("deep_research", 25))
    quota = research.project(payload, tier="plus", seat=seat(0, seats=0, trial=True), now=FIXED)
    assert (quota.share, quota.remaining) == (25, 25)


def test_试用最多只能用到未分配的那一份():
    payload = init_payload(("deep_research", 25))
    quota = research.project(payload, tier="plus", seat=seat(0, seats=4, trial=True), now=FIXED)
    assert quota.share == 25 - (7 + 6 + 6 + 6)  # 25 分 4 席：余数给前面的席位
    assert quota.remaining == 0


# ---------------------------------------------------------------- 恢复时间

def test_没用过的桶不给恢复时间():
    """实测里未使用的桶报的是「当前时间 + 窗口长度」，每次读都在漂移。
    拿它当恢复时间，界面上就是一个永远往后跑的日期（PRD 第 64 题）。"""
    payload = init_payload(("deep_research", 25))
    assert research.project(payload, tier="plus", seat=seat(0), now=FIXED).resets_at == 0


def test_用过的桶给出恢复时间():
    payload = init_payload(("deep_research", 24))
    assert research.project(payload, tier="plus", seat=seat(0), now=FIXED).resets_at == FIXED + WINDOW


def test_上游没有报这个桶时按没有剩余处理():
    """宁可保守显示 0，也不能拿一个不存在的读数当额度发出去。"""
    quota = research.project(init_payload(("image_gen", 120)), tier="plus", seat=seat(0),
                             now=FIXED)
    assert (quota.remaining, quota.share) == (0, 0)
    assert quota.note == "上游没有报深度研究额度"


def test_响应不是字典也不炸():
    assert research.project(None, tier="plus", seat=seat(0), now=FIXED).remaining == 0


# ---------------------------------------------------------------- 只观测的额度

def test_生图与上传只报上游读数不做分配():
    """实测：生图不扣上游额度（120 → 120）；上传的扣减机理只是推断。
    所以这两个不能算「还剩几次」，只能显示「上游现在报剩余多少」。"""
    payload = init_payload(("deep_research", 24), ("image_gen", 120), ("file_upload", 79))
    assert research.observed(payload) == {"image_gen": 120, "file_upload": 79}

    # 生图桶的读数不参与研究额度的计算
    only_image = init_payload(("image_gen", 120))
    assert research.project(only_image, tier="plus", seat=seat(0), now=FIXED).remaining == 0


def test_上游多给的桶不会被悄悄丢掉():
    """旧系统按固定 5 个名字挑着读，隐藏的桶会被静默丢弃——一个盲点。"""
    payload = init_payload(("deep_research", 24), ("some_new_feature", 7))
    assert users_ok(payload, "deep_research", "some_new_feature")
    assert research.buckets(payload)["some_new_feature"].remaining == 7


def test_形状不对的条目跳过而不是当成零():
    payload = {"limits_progress": [{"feature_name": "deep_research", "remaining": 24},
                                   {"feature_name": "broken"},
                                   "不是字典",
                                   {"remaining": 5}]}
    assert list(research.buckets(payload)) == ["deep_research"]


# ---------------------------------------------------------------- 席位上下文

@pytest.fixture
def seat_table(db):
    def _seat(user_id, account_id, entitlement_id, *, state="active"):
        with db.write() as conn:
            conn.execute("INSERT OR IGNORE INTO users(user_id, email, password_hash, created_at)"
                         " VALUES (?,?,?,?)", (user_id, f"{user_id}@example.com", "x", FIXED))
            conn.execute(
                "INSERT INTO entitlements(entitlement_id, user_id, tier, vehicle, starts_at,"
                " ends_at, created_at) VALUES (?,?,'plus',5,?,?,?)",
                (entitlement_id, user_id, FIXED, FIXED + 30 * DAY, FIXED))
            conn.execute(
                "INSERT INTO seats(entitlement_id, account_id, state, reason, assigned_at)"
                " VALUES (?,?,?,'assign',?)", (entitlement_id, account_id, state, FIXED))

    def _trial(user_id, account_id):
        """试用挂载：不占付费席位数（第 4 章 4.2）。"""
        with db.write() as conn:
            conn.execute("INSERT OR IGNORE INTO users(user_id, email, password_hash, created_at)"
                         " VALUES (?,?,?,?)", (user_id, f"{user_id}@example.com", "x", FIXED))
            conn.execute(
                "INSERT INTO trial_mounts(user_id, account_id, state, mounted_at)"
                " VALUES (?,?,'active',?)", (user_id, account_id, FIXED))

    return _seat, _trial


def test_席位按座位先后编号(db, seed, seat_table):
    account = seed()
    paid, _ = seat_table
    for i in range(3):
        paid(f"u_member{i}", account, f"e_member{i}")
    info = run(research.seat_of(db, account_id=account, user_id="u_member1", now=FIXED))
    # index 是「第几个入座的人」（0 起）；seats 是**这辆车的座位数**，不是车上坐了几个。
    # 坐了几个人会变，车的座位数不会——额度份额要按后者切才稳。
    assert (info.index, info.seats, info.occupied, info.trial) == (1, 5, 3, False)


def test_试用乘客被标出来(db, seed, seat_table):
    """试用挂载不占付费席位数（所以车上的付费席位是 0），但要知道他是试用的。"""
    account = seed()
    _, trial = seat_table
    trial("u_trial", account)
    info = run(research.seat_of(db, account_id=account, user_id="u_trial", now=FIXED))
    assert (info.index, info.seats, info.occupied, info.trial) == (0, 0, 0, True)


def test_已经释放的席位不算车上的人(db, seed, seat_table):
    """换号走了的人不占座位，也不该让别人少分一份。"""
    account = seed()
    paid, _ = seat_table
    paid("u_here", account, "e_here")
    paid("u_gone", account, "e_gone", state="released")
    info = run(research.seat_of(db, account_id=account, user_id="u_here", now=FIXED))
    assert (info.index, info.occupied) == (0, 1)


def test_到期权益不再占席位(db, seed, seat_table):
    account = seed()
    paid, _ = seat_table
    paid("u_expired", account, "e_expired")
    with db.write() as conn:
        conn.execute("UPDATE entitlements SET ends_at=? WHERE entitlement_id='e_expired'",
                     (clock.now() - 1,))
    info = run(research.seat_of(db, account_id=account, user_id="u_expired", now=FIXED))
    assert (info.index, info.seats) == (0, 0)


# ---------------------------------------------------------------- 界面上的额度

@pytest.fixture(autouse=True)
def clean_observed():
    """读数缓存在进程里，测试之间要互不影响。"""
    research._last.clear()
    yield
    research._last.clear()


def test_界面拿到的余量是本席位的那一份(db, seed, seat_table):
    """PRD 第 64 题：剩余次数 + 下次恢复时间。给的是本席位的份，不是整车的池子。"""
    account = seed()
    paid, _ = seat_table
    for i in range(5):
        paid(f"u_member{i}", account, f"e_member{i}")
    research.observe(account, init_payload(("deep_research", 23)))

    view = run(research.quota_view(db, "u_member4", now=FIXED))

    assert view["remaining"] == 5
    assert view["share"] == 5
    assert view["resets_at"] == FIXED + WINDOW


def test_还没有读数时不显示数字(db, seed, seat_table):
    """猜一个「剩余 N 次」比不显示更坏。注入脚本拿到非 200 就不会渲染那一格。"""
    account = seed()
    paid, _ = seat_table
    paid("u_member0", account, "e_member0")

    with pytest.raises(NotFound):
        run(research.quota_view(db, "u_member0", now=FIXED))


def test_没有席位的人没有研究额度(db, seed):
    """Free 用户站在免费号上，深度研究不在他的套餐里。
    按 404 回，注入脚本拿到非 200 就不渲染那一格。"""
    with pytest.raises(NotFound):
        run(research.quota_view(db, "u_free_no_seat", now=FIXED))


def test_试用乘客看到的是未分配的部分(db, seed, seat_table):
    account = seed()
    paid, trial = seat_table
    for i in range(5):
        paid(f"u_member{i}", account, f"e_member{i}")
    trial("u_trial", account)
    research.observe(account, init_payload(("deep_research", 25)))

    view = run(research.quota_view(db, "u_trial", now=FIXED))

    assert view["remaining"] == 0
    assert view["note"] == "深度研究暂不可用"


def test_只记深度研究的读数():
    """生图那个桶不参与分配，不该被当成额度记下来。"""
    research.observe("a_x", init_payload(("image_gen", 120)))
    assert "a_x" not in research._last
    research.observe("a_x", init_payload(("deep_research", 25), ("image_gen", 120)))
    assert research._last["a_x"].remaining == 25
