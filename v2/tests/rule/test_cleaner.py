"""上游适配器：释放前的清理与读回验证（方案 3.3 / 4.6）。

**完全离线**：出网那一步被换成一个记录请求的假上游，不碰真上游、不需要真账号。
被验证的是「这一层承诺的性质」，不是上游此刻的行为。

最要紧的一条性质在这里：

    读不通 → 一个写请求都不发（猜错的方向是「安全但没清成」，不是「删错东西」）
"""
import asyncio
import json
from urllib.parse import urlsplit

import pytest

from chatshare.pool import accounts, release
from chatshare.upstream import checks as checks_mod
from chatshare.upstream import cleaner, client
from chatshare.upstream.gate import Gate
from test_pool_fixtures import lifecycle_of, rows

TARGETS = release.CLEANUP_TARGETS
SESSION = checks_mod.SESSION_PATH
ACCOUNT_ID = "acc-0001"

MEMORIES = cleaner.MEMORIES_PATH
CLEAR_MEMORIES = cleaner.CLEAR_MEMORIES_PATH
INSTRUCTIONS = cleaner.INSTRUCTIONS_PATH
SETTINGS = cleaner.SETTINGS_PATH
SETTING_WRITE = cleaner.SETTING_WRITE_PATH
GIZMOS = cleaner.GIZMOS_PATH
LIBRARY = cleaner.LIBRARY_NODES_PATH
TRASH = cleaner.LIBRARY_TRASH_PATH


def run(coro):
    return asyncio.run(coro)


def session_payload():
    return {"accessToken": "at-value", "user": {"id": "user-1"},
            "account": {"id": ACCOUNT_ID}}


# ---------------------------------------------------------------- 假上游


class FakeAccount:
    """一个号在上游那一侧的样子。清掉的东西真的会从这份状态里消失。"""

    def __init__(self, *, memories=True, instructions=True, settings=True, workspace=True):
        self.memories = ([{"id": "mem-1", "content": "我是北京的一名医生"}]
                         if memories else [])
        self.instructions = {
            "object": "user_system_message_detail", "enabled": True,
            "about_user_message": "上一个人的自述", "about_model_message": "",
            "name_user_message": "老王", "role_user_message": "医生",
            "traits_model_message": "用中文回答", "other_user_message": "上一个人的自述",
            "disabled_tools": [],
        } if instructions else {"enabled": False,
                                **{name: "" for name in cleaner.INSTRUCTION_FIELDS}}
        self.settings = ({"theme": "dark", "m3m": True, "sunshine": True,
                          "hive_referenced_in_internal_knowledge": True}
                         if settings else {"theme": "dark", "m3m": False, "sunshine": False})
        self.gizmos = [{"gizmo": {"id": "g-1"}}, {"gizmo": {"id": "g-2"}}] if workspace else []
        self.files = [{"id": "f-1", "kind": "file"}] if workspace else []
        self.trash = ["f-0"] if workspace else []
        self.trash_emptied = False
        self.patches: list[dict] = []
        self.setting_writes: list[dict] = []
        self.fail: dict[str, object] = {}      # 路径前缀 → 要返回的应答 / 异常

    # --- 应答 ---

    def reply(self, status, payload):
        return client.Upstream(status=status, headers={},
                               body=json.dumps(payload).encode())

    def handle(self, call):
        method, path, query = call["method"], call["path"], call["query"]
        for prefix, failure in self.fail.items():
            if path.startswith(prefix):
                if isinstance(failure, BaseException):
                    raise failure
                return failure
        if path == SESSION:
            return self.reply(200, session_payload())
        if path == MEMORIES:
            return self.reply(200, {"memories": list(self.memories),
                                    "memory_max_tokens": 10000, "memory_num_tokens": 0})
        if path == CLEAR_MEMORIES:
            assert call["json"] == {}          # 不回带 delete_history：清理不碰对话
            self.memories = []
            return self.reply(200, {"ok": True})
        if path == INSTRUCTIONS:
            if method == "GET":
                return self.reply(200, dict(self.instructions))
            for name in cleaner.INSTRUCTION_FIELDS:
                if name in call["json"]:
                    self.instructions[name] = call["json"][name]
            if "enabled" in call["json"]:
                self.instructions["enabled"] = call["json"]["enabled"]
            self.patches.append(call["json"])
            return self.reply(200, dict(self.instructions))
        if path == SETTINGS:
            return self.reply(200, {"settings": dict(self.settings)})
        if path == SETTING_WRITE:
            feature = dict(p.split("=", 1) for p in query.split("&") if "=" in p)["feature"]
            self.settings[feature] = call["json"] if call["json"] is not None else False
            self.setting_writes.append({"feature": feature, "json": call["json"]})
            return self.reply(200, {"ok": True})
        if path == GIZMOS:
            return self.reply(200, {"items": list(self.gizmos), "cursor": None})
        if path == LIBRARY:
            return self.reply(200, {"items": list(self.files), "cursor": None})
        if path.startswith("/backend-api/gizmos/"):
            gizmo_id = path.rsplit("/", 1)[1]
            self.gizmos = [g for g in self.gizmos if g.get("gizmo", {}).get("id") != gizmo_id]
            return self.reply(200, {"ok": True})
        if path.startswith("/backend-api/files/library/files/"):
            file_id = path.rsplit("/", 1)[1]
            self.files = [f for f in self.files if f.get("id") != file_id]
            self.trash.append(file_id)
            return self.reply(200, {"ok": True})
        if path == TRASH:
            self.trash = []
            self.trash_emptied = True
            return self.reply(200, {"ok": True})
        raise AssertionError(f"假上游没有这个接口: {method} {path}")


class FakeUpstream:
    def __init__(self, account: FakeAccount) -> None:
        self.account = account
        self.calls: list[dict] = []

    async def request(self, lease, method, url, *, headers=None, json_body=None,
                      stream=False, timeout=None):
        parts = urlsplit(url)
        call = {"method": method, "path": parts.path, "query": parts.query,
                "headers": {str(k).lower(): v for k, v in (headers or {}).items()},
                "json": json_body}
        self.calls.append(call)
        return self.account.handle(call)

    def writes(self) -> list[dict]:
        return [call for call in self.calls if call["method"] != "GET"]


@pytest.fixture
def upstream(monkeypatch, db):
    account = FakeAccount()

    async def request(lease, method, url, **kwargs):
        return await fake.request(lease, method, url, **kwargs)

    fake = FakeUpstream(account)
    monkeypatch.setattr(client, "request", request)
    return fake


@pytest.fixture
def seeded(db, upstream, seed):
    """一个装好凭据、可以清理的号。"""
    account = seed()
    run(accounts.put_credential(db, account, "sess", "sess-cookie-value"))
    return account


def lease_for(db, account):
    return run(Gate(db).acquire(account, "credential"))


def clean(cleaner_under_test, db, account, target):
    return run(cleaner_under_test.clear(lease_for(db, account), target))


def read_back(cleaner_under_test, db, account, target):
    return run(cleaner_under_test.read_back(lease_for(db, account), target))


# ---------------------------------------------------------------- 契约


def test_四样都在实现表里():
    """清单只有一份（pool.release.CLEANUP_TARGETS）；实现少一样就是一样没清。"""
    assert set(cleaner._TARGETS) == set(TARGETS)


def test_不认识的清理目标明确失败(db, seeded, upstream):
    with pytest.raises(cleaner.CleanupUnavailable):
        clean(cleaner.UpstreamCleaner(db), db, seeded, "everything")


def test_没有官网会话凭据就什么都不做(db, upstream, seed):
    account = seed()          # 没写凭据
    with pytest.raises(cleaner.CleanupUnavailable):
        read_back(cleaner.UpstreamCleaner(db), db, account, "memories")
    assert upstream.calls == []


# ---------------------------------------------------------------- 先读再写


def test_读不通时一个写请求都不发(db, seeded, upstream):
    """**这是本任务最要紧的一条性质。**

    读接口猜错了 → 读失败 → 抛 → 号停在「不可分配」，没有造成任何损害。
    """
    upstream.account.fail[MEMORIES] = upstream.account.reply(500, {})

    with pytest.raises(cleaner.CleanupUnavailable):
        clean(cleaner.UpstreamCleaner(db), db, seeded, "memories")

    assert upstream.writes() == []
    assert upstream.account.memories                      # 内容还在，一个字节都没删


def test_连不上上游时一个写请求都不发(db, seeded, upstream):
    upstream.account.fail[MEMORIES] = client.UpstreamNetworkError("出口连不上")

    with pytest.raises(client.UpstreamNetworkError):
        clean(cleaner.UpstreamCleaner(db), db, seeded, "memories")

    assert upstream.writes() == []
    assert upstream.account.memories


def test_读到的形状不认识时一个写请求都不发(db, seeded, upstream):
    """「读到了但看不懂」也不能当成「已经空了」。"""
    upstream.account.fail[MEMORIES] = upstream.account.reply(200, {"whatever": 1})

    with pytest.raises(cleaner.CleanupUnavailable):
        clean(cleaner.UpstreamCleaner(db), db, seeded, "memories")

    assert upstream.writes() == []
    assert upstream.account.memories


def test_读回读不通绝不返回空(db, seeded, upstream):
    upstream.account.fail[MEMORIES] = upstream.account.reply(500, {})
    with pytest.raises(cleaner.CleanupUnavailable):
        read_back(cleaner.UpstreamCleaner(db), db, seeded, "memories")


def test_写被拒也算没清干净(db, seeded, upstream):
    upstream.account.fail[CLEAR_MEMORIES] = upstream.account.reply(403, {})

    with pytest.raises(cleaner.CleanupUnavailable):
        clean(cleaner.UpstreamCleaner(db), db, seeded, "memories")

    assert upstream.account.memories                      # 上游没接受，内容还在


def test_本来就已经干净就不再写(db, upstream, seed):
    """每一次写都是一次真实的上游改动，没有必要不写。"""
    account = seed()
    run(accounts.put_credential(db, account, "sess", "sess-cookie-value"))
    upstream.account.memories = []

    clean(cleaner.UpstreamCleaner(db), db, account, "memories")

    assert upstream.writes() == []


# ---------------------------------------------------------------- 四样各自做什么


def test_清空记忆用一次请求并且带工作区标识(db, seeded, upstream):
    clean(cleaner.UpstreamCleaner(db), db, seeded, "memories")

    sent = [c for c in upstream.writes() if c["path"] == CLEAR_MEMORIES]
    assert len(sent) == 1
    assert sent[0]["method"] == "DELETE"
    assert sent[0]["headers"]["chatgpt-account-id"] == ACCOUNT_ID
    assert sent[0]["headers"]["authorization"].startswith("Bearer ")
    assert upstream.account.memories == []
    assert read_back(cleaner.UpstreamCleaner(db), db, seeded, "memories") == ()


def test_记忆读回还有内容就是没清干净(db, seeded, upstream):
    upstream.account.fail[CLEAR_MEMORIES] = upstream.account.reply(200, {})

    clean(cleaner.UpstreamCleaner(db), db, seeded, "memories")

    left = read_back(cleaner.UpstreamCleaner(db), db, seeded, "memories")
    assert list(left) == ["记忆 mem-1"]                    # 只报编号，不报内容
    assert "医生" not in str(left)


def test_自定义指令只清有内容的字段(db, seeded, upstream):
    clean(cleaner.UpstreamCleaner(db), db, seeded, "instructions")

    patch = upstream.account.patches[0]
    assert set(patch) <= set(cleaner.INSTRUCTION_FIELDS) | {"enabled"}
    assert all(value == "" for key, value in patch.items()
               if key in cleaner.INSTRUCTION_FIELDS)
    assert patch["enabled"] is False
    assert upstream.account.instructions["traits_model_message"] == ""
    assert read_back(cleaner.UpstreamCleaner(db), db, seeded, "instructions") == ()


def test_自定义指令读回只报字段名不报内容(db, seeded, upstream):
    upstream.account.fail[INSTRUCTIONS] = upstream.account.reply(200, {
        "object": "user_system_message_detail", "enabled": True,
        "about_user_message": "我是北京的一名医生", "other_user_message": ""})

    left = read_back(cleaner.UpstreamCleaner(db), db, seeded, "instructions")

    assert list(left) == ["about_user_message"]
    assert "医生" not in str(left)


def test_形状不认识的自定义指令不折算成空(db, seeded, upstream):
    upstream.account.fail[INSTRUCTIONS] = upstream.account.reply(200, {"enabled": False})
    with pytest.raises(cleaner.CleanupUnavailable):
        read_back(cleaner.UpstreamCleaner(db), db, seeded, "instructions")


def test_个性化只动清单里的开关(db, seeded, upstream):
    """清单之外的东西（比如 theme）不在这里读写：不知道它的「干净」值是什么。"""
    clean(cleaner.UpstreamCleaner(db), db, seeded, "personalization")

    assert [w["feature"] for w in upstream.account.setting_writes] == [
        "m3m", "sunshine", "hive_referenced_in_internal_knowledge"]
    # 写法与旧系统一致：查询参数带 feature/value，没有请求体。
    assert all(w["json"] is None for w in upstream.account.setting_writes)
    assert upstream.account.settings["m3m"] is False
    assert upstream.account.settings["theme"] == "dark"    # 不碰
    assert read_back(cleaner.UpstreamCleaner(db), db, seeded, "personalization") == ()


def test_个人空间删掉内容并清空回收站(db, seeded, upstream):
    clean(cleaner.UpstreamCleaner(db), db, seeded, "workspace")

    assert upstream.account.gizmos == [] and upstream.account.files == []
    assert upstream.account.trash == [] and upstream.account.trash_emptied
    deleted = [c["path"] for c in upstream.writes() if c["method"] == "DELETE"]
    assert deleted == ["/backend-api/gizmos/g-1", "/backend-api/gizmos/g-2",
                       "/backend-api/files/library/files/f-1", TRASH]
    assert read_back(cleaner.UpstreamCleaner(db), db, seeded, "workspace") == ()


def test_列表没读完就不报干净也不动手(db, seeded, upstream):
    """读不完的清单不能拿来下「已经空了」的结论。"""
    upstream.account.fail[GIZMOS] = upstream.account.reply(
        200, {"items": [{"gizmo": {"id": "g-1"}}], "cursor": "more"})

    left = read_back(cleaner.UpstreamCleaner(db), db, seeded, "workspace")
    assert any("没读完" in str(item) for item in left)

    with pytest.raises(cleaner.CleanupUnavailable):
        clean(cleaner.UpstreamCleaner(db), db, seeded, "workspace")
    assert upstream.writes() == []


def test_编号读不出来就不猜着删(db, seeded, upstream):
    upstream.account.fail[GIZMOS] = upstream.account.reply(
        200, {"items": [{"gizmo": {}}], "cursor": None})

    with pytest.raises(cleaner.CleanupUnavailable):
        clean(cleaner.UpstreamCleaner(db), db, seeded, "workspace")

    assert upstream.writes() == []


# ---------------------------------------------------------------- 与释放流程合起来


def test_走完释放流程四样都清干净才放回池子(db, seeded, upstream):
    """把池子那条释放流程整条跑一遍：清 → 读回 → 标记可分配。"""
    result = run(release.release_account(db, seeded, gate=Gate(db),
                                        cleaner=cleaner.UpstreamCleaner(db)))

    assert result.ok is True
    assert set(result.cleaned) == set(TARGETS) and result.remaining == ()
    assert lifecycle_of(db, seeded) == "normal"


def test_有一项没清干净就不放回池子(db, seeded, upstream):
    """记忆没清掉，号就不许回池子——否则上一个人的信息会进下一个人的对话。"""
    upstream.account.fail[CLEAR_MEMORIES] = upstream.account.reply(200, {})

    result = run(release.release_account(db, seeded, gate=Gate(db),
                                        cleaner=cleaner.UpstreamCleaner(db)))

    assert result.ok is False
    assert [target for target, _ in result.remaining] == ["memories"]
    assert lifecycle_of(db, seeded) == "probing"
    assert rows(db, "SELECT status FROM accounts WHERE account_id=?",
                (seeded,))[0]["status"] == "probing"


def test_一项清不动不放弃其余(db, seeded, upstream):
    """多清干净一项是一项：剩下的那一项会拦住分配，不会静默通过。"""
    upstream.account.fail[SETTINGS] = upstream.account.reply(500, {})

    result = run(release.release_account(db, seeded, gate=Gate(db),
                                        cleaner=cleaner.UpstreamCleaner(db)))

    assert result.ok is False
    assert [target for target, _ in result.remaining] == ["personalization"]
    assert set(result.cleaned) == {"memories", "instructions", "workspace"}


def test_清理借的是闸口的凭据通道(db, seeded, upstream):
    """出网只有一个门：出口与指纹由闸口定，清理不能自己挑。"""
    lease = lease_for(db, seeded)
    run(cleaner.UpstreamCleaner(db).read_back(lease, "memories"))
    assert lease.kind == "credential"
    assert lease.egress_url.startswith("http")
