"""Session-token rotation must migrate the account row, not orphan it.

When a ``sess-`` cookie rotates upstream, the old cookie stops working. The
rotation handler rewrites every map that is keyed by the token -- refresh_map,
token_list, fp_map, routing bindings -- but used to leave the SQLite ``accounts``
row behind. Two things followed:

  * the stale row stayed in the pool and stayed *selectable*, so a share of
    requests were routed to a credential upstream had already invalidated;
  * the new key had no row, and ``persist_refresh_map`` -- which upserted
    refresh_info for every key it saw -- inserted one carrying only refresh_info,
    leaving plan_type and real_email NULL.

The pool therefore grew one dead row per rotation. These tests pin the row
count *and* the metadata, because a fix that only deletes the stale row would
still lose the plan tier.

The second half of the file pins the same invariant against the paths that
*write about* a token rather than migrate it. ``verify_token`` holds the token the
request carried; when that request is the one that rotated the cookie, the row has
already moved to the new key. Any write that upserted by that old token put a row
back for an invalidated credential -- ``status='healthy'``, plan_type filled in, so
it stayed in ``token_list`` and stayed selectable. Measured on production
2026-09-14: rows appeared while the container was running, no restart involved.
"""
import itertools
import json
import time

import pytest

import utils.globals as globals
import utils.store as store
from chatgpt import refreshToken
from chatgpt.authorization import refresh_all_tokens, verify_token
from chatgpt.refreshToken import _migrate_session_key

# 每个用例一组唯一 token：测试库是 session 级共享的，用固定值会互相污染。
_seq = itertools.count()


def _keys():
    n = next(_seq)
    return f"sess-old-{n}", f"sess-new-{n}"


def _seed_account(token, plan="pro", email="rotate@example.test"):
    store.upsert_account(
        token,
        plan_type=plan,
        real_email=email,
        nickname="Rotate Me",
        status="healthy",
        proxy_name="IP-9",
        impersonate="chrome120",
        user_agent="UA/1.0",
        fingerprint='{"junk": true}',
    )
    return store.get_account(token)


def _rows_for(email):
    return [r for r in store.list_accounts() if r.get("real_email") == email]


async def test_rotation_moves_the_account_row_to_the_new_token():
    old, new = _keys()
    _seed_account(old)
    await _migrate_session_key(old, new, "access-token-xyz", int(time.time()) + 3600)

    assert store.get_account(old) is None, "旧 token 不应还留在号池里（它已经失效了）"
    assert store.get_account(new) is not None, "新 token 必须接管旧行，否则号池会累积死行"


async def test_rotation_preserves_plan_and_identity_on_the_moved_row():
    old, new = _keys()
    _seed_account(old, plan="pro", email="rotate@example.test")
    await _migrate_session_key(old, new, "access-token-xyz", int(time.time()) + 3600)

    moved = store.get_account(new)
    assert moved["plan_type"] == "pro", "档位丢了，这一行就不会再被任何档位选中"
    assert moved["real_email"] == "rotate@example.test"
    assert moved["proxy_name"] == "IP-9"
    assert moved["impersonate"] == "chrome120"


async def test_rotation_leaves_exactly_one_row():
    """一次轮换只能留下一个新行，不能「旧行 + 裸新行」两条。"""
    old, new = _keys()
    _seed_account(old)

    await _migrate_session_key(old, new, "access-token-xyz", int(time.time()) + 3600)

    rows = [r for r in store.list_accounts() if r["token"] in (old, new)]
    assert len(rows) == 1, f"轮换后应仍是 1 行，实际 {len(rows)} 行"
    assert rows[0]["token"] == new


async def test_repeated_rotation_stays_at_one_row():
    """反复轮换不应线性增长 —— 这正是生产库里累积出 11 行 Pro 的路径。"""
    old, new = _keys()
    _seed_account(old)
    key = old
    keys = [old]
    for i in range(5):
        nxt = f"{new}-{i}"
        keys.append(nxt)
        await _migrate_session_key(key, nxt, f"access-{i}", int(time.time()) + 3600)
        key = nxt

    rows = [r for r in store.list_accounts() if r["token"] in keys]
    assert len(rows) == 1, f"5 次轮换后应仍是 1 行，实际 {len(rows)} 行"
    assert rows[0]["plan_type"] == "pro"
    assert rows[0]["token"] == key


async def test_rotation_does_not_invent_an_account_identity():
    """轮换未知 key 不应在号池里留下任何行。

    refresh_info / fingerprint 只是对已有账号的注解，不构成「账号存在」的证据。
    因此源行不存在时，轮换既不能改名（无行可改），也不能让注解持久化凭空插行。
    """
    old, new = _keys()
    await _migrate_session_key(old, new, "a", int(time.time()) + 3600)
    rows = [r for r in store.list_accounts() if r["token"] in (old, new)]
    assert rows == [], f"轮换不得在号池里留下任何行，实际 {rows}"


async def test_refresh_map_persistence_never_invents_a_row():
    """refresh_info 是「描述账号」的，不是「账号存在」的证据。

    旧实现用 upsert 落 refresh_info，于是只要内存 map 里有个 token（例如轮换后
    源行已不在），就会凭空插出一张 plan_type 为空的账号行，永久留在号池清单里。
    """
    import utils.globals as globals

    ghost = "sess-ghost-without-a-row"
    globals.refresh_map[ghost] = {"token": "x", "timestamp": int(time.time())}
    try:
        globals.persist_refresh_map()
        assert store.get_account(ghost) is None, "refresh_info 不应创建账号行"
    finally:
        globals.refresh_map.pop(ghost, None)


async def test_refresh_info_still_reaches_an_existing_account():
    """守住反向：已有账号的 refresh_info 必须照常写进去。"""
    import utils.globals as globals

    old, _ = _keys()
    _seed_account(old)
    globals.refresh_map[old] = {"token": "y", "timestamp": int(time.time()), "marker": "kept"}
    try:
        globals.persist_refresh_map()
        row = store.get_account(old)
        assert row["refresh_info"] is not None, "已有账号的 refresh_info 丢了"
        assert "kept" in row["refresh_info"]
        assert row["plan_type"] == "pro", "注解不应覆盖档位"
    finally:
        globals.refresh_map.pop(old, None)


# ---------------------------------------------------------------------------
# 元数据写入不得把一个 token 变成号池库存
#
# 判据：唯一的「入库」写点是成员关系写入（``persist_token_list`` ->
# ``sync_account_presence``）与一次性 ``store.migrate``；其余按 token 写的
# helper 都只能注解已有行。下面的用例走的是请求路径真实调用的那几个 helper。
# ---------------------------------------------------------------------------

def _metadata_writers(token, access_token=None):
    """请求路径上会按 token 写库的那几个 helper，参数取真实调用点的形状。

    ``verify_token`` 先换 token 再写身份，``get_fp`` / 绑定在同一个请求里跟上；
    它们拿到的都是**请求带来的那个 token**，不是轮换后的新 key。
    """
    globals.sync_account_plan(token, access_token)
    globals.fp_map[token] = {"user-agent": "UA/1.0", "impersonate": "chrome120", "proxy_url": "http://p"}
    globals.persist_fp_token(token)
    globals.routing_config.setdefault("bindings", {})[token] = {
        "proxy_name": "IP-1", "proxy_url": "http://p", "group": "G",
    }
    globals.persist_routing_config()


@pytest.fixture
def isolated_account_cache(monkeypatch):
    """把账户域内存缓存换成一次性副本，避免污染 session 级共享状态。"""
    monkeypatch.setattr(globals, "token_list", [])
    monkeypatch.setattr(globals, "error_token_list", [])
    monkeypatch.setattr(globals, "refresh_map", {})
    monkeypatch.setattr(globals, "fp_map", {})
    monkeypatch.setattr(globals, "routing_config", {"proxies": [], "bindings": {}, "account_meta": {}})
    monkeypatch.setattr(globals, "_plan_synced", set())
    return globals


async def test_metadata_writes_never_admit_a_token_to_the_pool(db, isolated_account_cache, make_access_token):
    """没有任何成员关系写入时，身份/指纹/绑定都不得凭空造出一行。

    这是生产库里那三条 ``plan_type=unknown`` 行的入池路径：请求带着一个号池从未
    接纳过的 token 进来，元数据 helper 用 upsert 把它写成了永久库存。
    """
    ghost = "sess-never-admitted"
    _metadata_writers(ghost, make_access_token(plan_type="pro"))

    assert store.get_account(ghost) is None, "元数据写入把一个从未入库的 token 变成了号池账号"


async def test_metadata_writes_do_not_resurrect_a_rotated_away_token(db, isolated_account_cache, make_access_token):
    """轮换掉的旧 token 不能被同一请求里的元数据写入「救回来」。

    ``verify_token`` 拿的是请求带来的 token。请求自己触发了 cookie 轮换时，行已经
    迁到新 key 上；此时按旧 token 写 plan_type/指纹/绑定，必须在 ``accounts`` 里
    查无此行 —— 否则每次轮换都留下一条 plan_type 齐全、状态健康、仍可被选中的死行。
    """
    old, new = _keys()
    _seed_account(old)
    await _migrate_session_key(old, new, "access-token-xyz", int(time.time()) + 3600)

    before = len(store.list_accounts())
    globals.token_list[:] = [new]
    globals.error_token_list[:] = []

    _metadata_writers(old, make_access_token(plan_type="pro"))

    assert store.get_account(old) is None, "轮换掉的旧 token 被元数据写入复活了"
    assert len(store.list_accounts()) == before, "元数据写入让号池行数增长了"


async def test_metadata_writes_still_annotate_an_imported_account(db, isolated_account_cache, make_access_token):
    """守住反向：已入库账号的身份/指纹/绑定必须照常落到它自己那一行上。

    成员关系由导入路径（``persist_token_list``）建立，身份只是注解 —— 注解必须
    仍然生效，否则新导入的账号在首次请求后仍不会归池。
    """
    token = "sess-imported-account"
    globals.token_list[:] = [token]
    globals.persist_token_list()

    _metadata_writers(token, make_access_token(plan_type="pro", email="imported@example.test",
                                               name="Imported"))

    row = store.get_account(token)
    assert row["plan_type"] == "pro", "已入库账号的身份注解必须生效，否则它不会归池"
    assert row["real_email"] == "imported@example.test"
    assert row["nickname"] == "Imported"
    assert row["fingerprint"] is not None


# ---------------------------------------------------------------------------
# 重启不变量：一次重启不得让 accounts 增长
# ---------------------------------------------------------------------------

class _RotatingCookies:
    def __init__(self, value):
        self._value = value

    def items(self):
        return [("__Secure-next-auth.session-token", self._value)]


class _RotatingResponse:
    status_code = 200
    headers = {"content-type": "application/json"}

    def __init__(self, access_token, cookie_value):
        self.text = json.dumps({"accessToken": access_token})
        self.cookies = _RotatingCookies(cookie_value)


class _RotatingUpstream:
    """每次会话刷新都回一个新 session-token —— 与 NextAuth 滚动续期一致。"""

    def __init__(self, access_token):
        self._access_token = access_token
        self.rotations = 0

    def __call__(self, **_kwargs):
        return self

    async def get(self, *_args, **_kwargs):
        self.rotations += 1
        return _RotatingResponse(self._access_token, f"cookie-{self.rotations}")

    async def close(self):
        pass


# ---------------------------------------------------------------------------
# 两条触发路径：① 启动时的全量刷新　② 运行期的请求内轮换
#
# 缺陷不在某一个触发点上，而在写入语义上：身份/指纹/绑定用 upsert 写库，谁来调用
# 都会插行。所以两条路径共用同一组写入 helper（``_metadata_writers``），也就共用
# 同一个修复；下面两条用例分别钉住启动与运行期，避免只修一半。
# ---------------------------------------------------------------------------

async def test_a_runtime_request_that_rotates_adds_no_row(db, isolated_account_cache, monkeypatch,
                                                         make_access_token):
    """运行期（无重启）：请求自己触发轮换，随后同一请求按旧 key 写元数据。

    轮换不需要重启 —— 服务跑着的时候任何一次刷新都可能轮换 cookie，而触发它的那个
    请求手里还攥着旧 key。这条路径正是生产上「17:27 13 行 → 17:29 14 行」那段增长
    （容器没有重启）。
    """
    access_token = make_access_token(plan_type="pro", email="rotate@example.test", name="Rotate")
    upstream = _RotatingUpstream(access_token)
    monkeypatch.setattr(refreshToken, "Client", upstream)
    monkeypatch.setattr(refreshToken, "get_bound_proxy", lambda _t: None)
    monkeypatch.setattr(refreshToken, "proxy_url_list", [])

    token = "sess-runtime-rotation"
    globals.token_list[:] = [token]
    globals.persist_token_list()
    store.upsert_account(token, plan_type="pro", real_email="rotate@example.test", status="healthy")
    before = len(store.list_accounts())

    assert await verify_token(token), "用例前提：账号健康，这次请求应换出 access token"

    assert upstream.rotations >= 1, "用例前提：这次请求触发了 cookie 轮换"
    assert store.get_account(token) is None, "被轮换掉的旧 token 不得留下行"
    assert len(store.list_accounts()) == before, "运行期轮换后行数不得增长"


async def test_restart_cycles_do_not_grow_the_account_table(db, isolated_account_cache, monkeypatch,
                                                           make_access_token):
    """重启前后行数不增长：N 次「重启 + 全量刷新 + 请求路径元数据写入」后仍是 1 行。

    这是本项的结果不变量。每次重启都做 ``refresh_all_tokens``（启动时的那次全量
    刷新），上游每次都给新 cookie，因此每个账号每轮都会轮换一次；随后按请求的真实
    形状写身份/指纹/绑定（请求带的是轮换前的 token）。
    """
    access_token = make_access_token(plan_type="pro", email="rotate@example.test", name="Rotate")
    upstream = _RotatingUpstream(access_token)
    monkeypatch.setattr(refreshToken, "Client", upstream)
    monkeypatch.setattr(refreshToken, "get_bound_proxy", lambda _t: None)
    monkeypatch.setattr(refreshToken, "proxy_url_list", [])

    token = "sess-restart-cycle"
    globals.token_list[:] = [token]
    globals.persist_token_list()
    store.upsert_account(token, plan_type="pro", real_email="rotate@example.test", status="healthy")

    counts = [len(store.list_accounts())]
    for _boot in range(3):
        # 重启：内存缓存从 SQLite 重装（globals 导入时走的就是这条路径）
        loaded = store.load_all()
        globals.token_list[:] = loaded["token_list"]
        globals.error_token_list[:] = loaded["error_token_list"]
        globals.refresh_map.clear()
        globals.refresh_map.update(loaded["refresh_map"])
        monkeypatch.setattr(globals, "_plan_synced", set())

        stale = list(globals.token_list)
        await refresh_all_tokens(force_refresh=True)

        # 请求路径：带着轮换前的 token 写身份/指纹/绑定
        for old in stale:
            _metadata_writers(old, access_token)

        counts.append(len(store.list_accounts()))

    assert upstream.rotations >= 3, "用例前提：每轮重启都发生了轮换"
    assert counts == [1, 1, 1, 1], f"重启后号池行数增长了：{counts}"

    live = store.list_accounts()
    assert live[0]["plan_type"] == "pro", "唯一幸存的行必须还带着档位（档位丢了它就不归池）"


async def test_normal_session_rotation_moves_tags_and_preserves_other_accounts(db, isolated_account_cache):
    from utils.antiban.concurrency import anon_id
    old, new = _keys()
    _seed_account(old)
    store.set_meta('pool.account_tags.v1', json.dumps({anon_id(old): ['供应商A', '重点'], 'anon:other': ['其他']}))
    await _migrate_session_key(old, new, 'synthetic-access', int(time.time()) + 3600)
    assert json.loads(store.get_meta('pool.account_tags.v1')) == {
        anon_id(new): ['供应商A', '重点'], 'anon:other': ['其他']}
    assert store.get_account(old) is None


def test_tag_migration_is_atomic_with_the_account_rename(db):
    from utils.antiban.concurrency import anon_id
    old, new = _keys()
    _seed_account(old)
    store.set_meta('pool.account_tags.v1', json.dumps({anon_id(old): ['kept']}))
    with store._connect() as conn:
        conn.execute("CREATE TRIGGER fail_tag_rotation BEFORE UPDATE ON meta WHEN NEW.key='pool.account_tags.v1' BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
    try:
        assert store.rename_account(old, new) is False
        assert store.get_account(old) is not None
        assert store.get_account(new) is None
        assert json.loads(store.get_meta('pool.account_tags.v1')) == {anon_id(old): ['kept']}
    finally:
        with store._connect() as conn:
            conn.execute('DROP TRIGGER fail_tag_rotation')


async def test_failed_rename_does_not_move_or_persist_runtime_maps(db, isolated_account_cache, monkeypatch):
    import copy
    old, new = _keys()
    _seed_account(old)
    globals.token_list[:] = [old]
    globals.refresh_map[old] = {'token': 'old-access'}
    globals.fp_map[old] = {'user-agent': 'test'}
    globals.routing_config['bindings'][old] = {'proxy_name': 'test'}
    globals.error_token_list[:] = [old]
    before = copy.deepcopy((globals.token_list, globals.refresh_map, globals.fp_map,
                            globals.routing_config, globals.error_token_list))
    writes = []
    monkeypatch.setattr(store, 'rename_account', lambda *args: False)
    for name in ('persist_refresh_map', 'persist_error_tokens', 'save_routing_config'):
        monkeypatch.setattr(refreshToken, name, lambda *a: writes.append('write'))
    for name in ('persist_token_list', 'persist_fp_map'):
        monkeypatch.setattr(globals, name, lambda *a: writes.append('write'))
    assert await _migrate_session_key(old, new, 'new-access', int(time.time()) + 3600) is False
    assert before == (globals.token_list, globals.refresh_map, globals.fp_map,
                      globals.routing_config, globals.error_token_list)
    assert writes == []


async def test_refresh_returns_503_when_rotation_cannot_be_persisted(db, isolated_account_cache,
                                                                  monkeypatch, make_access_token):
    from fastapi import HTTPException
    old = 'sess-failed-runtime-rotation'
    _seed_account(old)
    globals.token_list[:] = [old]
    upstream = _RotatingUpstream(make_access_token(plan_type='pro'))
    monkeypatch.setattr(refreshToken, 'Client', upstream)
    monkeypatch.setattr(refreshToken, 'get_bound_proxy', lambda t: None)
    monkeypatch.setattr(refreshToken, 'proxy_url_list', [])
    monkeypatch.setattr(store, 'rename_account', lambda *a: False)
    writes = []
    monkeypatch.setattr(refreshToken, 'persist_refresh_map', lambda: writes.append('write'))
    with pytest.raises(HTTPException) as error:
        await refreshToken.sess2ac(old, force_refresh=True)
    assert error.value.status_code == 503
    assert globals.token_list == [old]
    assert 'sess-cookie-1' not in globals.refresh_map
    assert writes == []
    assert store.get_account(old) is not None
    assert store.get_account('sess-cookie-1') is None
