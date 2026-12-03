"""Unit tests for utils.resp_cache (per-account TTL response cache)."""
import pathlib

import pytest

import utils.resp_cache as resp_cache


def test_cacheable_paths_and_methods():
    assert resp_cache.cacheable("backend-api/models", "GET") == 3600
    assert resp_cache.cacheable("backend-api/accounts/check/xyz", "GET") == 300
    # non-GET never cached
    assert resp_cache.cacheable("backend-api/models", "POST") is None
    assert resp_cache.cacheable("backend-api/models", "PUT") is None
    # non-cacheable paths
    assert resp_cache.cacheable("backend-api/me", "GET") is None
    assert resp_cache.cacheable("backend-api/conversation", "GET") is None  # POST-only list endpoint


def test_conversation_paths_are_never_cached():
    """conversation/ 前缀下没有一条「短期内不变」的契约，整体不缓存。

    stream_status / async-status 是活跃会话的进行中状态（真实浏览器基线里反复轮询），
    会话详情在同一会话内也会随消息增长而变；旧的 30s TTL 会让这些动态响应变陈旧，
    而按 conversation/{id} 的定向失效既覆盖不到全局状态路径，也挡不住活跃会话变更。
    """
    for path in (
        "backend-api/conversation/abc",
        "backend-api/conversation/abc/stream_status",
        "backend-api/conversation/abc/async-status",
        "backend-api/conversation/abc/textdocs",
        "backend-api/conversation/init",
    ):
        assert resp_cache.cacheable(path, "GET") is None, path


def test_cacheable_static_assets():
    # CDN 静态资源（cache-busted 不可变）长 TTL 缓存，让多用户冷启动也命中
    assert resp_cache.cacheable("assets/app-abc123.js", "GET") == 86400
    assert resp_cache.cacheable("assets/css/main.css", "GET") == 86400
    assert resp_cache.cacheable("assets/app-abc123.js", "POST") is None
    assert resp_cache.cacheable("assets/app-abc123.js", "PUT") is None


def test_set_get_roundtrip():
    resp_cache.invalidate_all()
    key = ("tok-a", "backend-api/models", ())
    entry = {"content": b'{"models": []}', "status": 200, "rheaders": {"content-type": "application/json"}}
    resp_cache.set(key, entry, 3600)
    got = resp_cache.get(key)
    assert got is not None
    assert got["content"] == entry["content"]
    assert got["status"] == 200
    assert "at" in got and "ttl" in got


def test_get_expires_after_ttl(monkeypatch):
    resp_cache.invalidate_all()
    clock = {"now": 1000.0}
    monkeypatch.setattr(resp_cache.time, "time", lambda: clock["now"])

    key = ("tok-a", "backend-api/accounts/check/", ())
    resp_cache.set(key, {"content": b"{}", "status": 200, "rheaders": {}}, 300)
    assert resp_cache.get(key) is not None

    # advance past TTL
    clock["now"] = 1000.0 + 301.0
    assert resp_cache.get(key) is None


def test_invalidate_path_prefix():
    resp_cache.invalidate_all()
    k1 = ("tok-a", "backend-api/conversation/conv-1", ())
    k2 = ("tok-a", "backend-api/conversation/conv-2", ())
    k3 = ("tok-a", "backend-api/models", ())
    for k in (k1, k2, k3):
        resp_cache.set(k, {"content": b"{}", "status": 200, "rheaders": {}}, 30)
    assert resp_cache.size() == 3

    resp_cache.invalidate_path_prefix("backend-api/conversation/conv-1")
    assert resp_cache.get(k1) is None
    assert resp_cache.get(k2) is not None  # different conversation untouched
    assert resp_cache.get(k3) is not None  # models untouched


def test_invalidate_all():
    resp_cache.invalidate_all()
    resp_cache.set(("tok-a", "backend-api/models", ()), {"content": b"{}", "status": 200, "rheaders": {}}, 3600)
    resp_cache.set(("tok-b", "backend-api/me", ()), {"content": b"{}", "status": 200, "rheaders": {}}, 60)
    assert resp_cache.size() == 2
    resp_cache.invalidate_all()
    assert resp_cache.size() == 0


def test_max_entries_evicts_oldest(monkeypatch):
    resp_cache.invalidate_all()
    monkeypatch.setattr(resp_cache, "_MAX_ENTRIES", 3)

    clock = {"now": 1000.0}
    monkeypatch.setattr(resp_cache.time, "time", lambda: clock["now"])
    for i in range(5):
        clock["now"] += 1.0
        resp_cache.set((f"tok-{i}", "backend-api/models", ()),
                       {"content": b"{}", "status": 200, "rheaders": {}}, 3600)

    assert resp_cache.size() == 3
    # 最旧的 tok-0/tok-1 被淘汰，保留最新 3 个
    assert resp_cache.get(("tok-0", "backend-api/models", ())) is None
    assert resp_cache.get(("tok-1", "backend-api/models", ())) is None
    assert resp_cache.get(("tok-2", "backend-api/models", ())) is not None
    assert resp_cache.get(("tok-4", "backend-api/models", ())) is not None


# --- 护栏：只允许「账号级 / 公开静态」路径进缓存表 ---------------------------------
#
# 缓存键的隔离粒度是账号级（req_token），同一账号下多个 seed 共享缓存条目，
# 用户级路径进 _TTLS 会造成跨用户泄漏。下面这组测试证明该改动会被拦下。


def test_current_ttls_are_all_cache_safe():
    """现有三条路径都是账号级或公开静态 —— 缓存表当前是安全的。"""
    resp_cache.validate_ttls()  # 不抛错
    for path, ttl in (("backend-api/models", 3600),
                      ("backend-api/accounts/check/", 300),
                      ("assets/", 86400)):
        assert path in resp_cache._TTLS
        assert resp_cache._TTLS[path] == ttl
        assert resp_cache.is_cache_safe(path) is True, path


def test_user_level_paths_are_not_cache_safe():
    """用户级路径（随 seed / 会话变化）一律不在允许清单内。"""
    for path in (
        "backend-api/conversation",
        "backend-api/conversation/abc",
        "backend-api/conversation/abc/stream_status",
        "backend-api/conversation/init",
        "backend-api/me",
        "backend-api/settings/",
        "backend-api/memories",
        "backend-api/user_system_messages",
    ):
        assert resp_cache.is_cache_safe(path) is False, path


def test_unknown_paths_are_denied_by_default():
    """允许清单是 default-deny：没被显式判定为账号级/公开静态的路径不许缓存。"""
    for path in (
        "backend-api/files/file-abc",
        "backend-api/gizmos/bootstrap",
        "backend-api/tasks",
        "backend-api/subscriptions",
    ):
        assert resp_cache.is_cache_safe(path) is False, path


def test_user_level_deny_wins_over_allowlist(monkeypatch):
    """允许与否决同时命中时否决优先：即使有人把用户级路径塞进允许清单也拦得住。"""
    monkeypatch.setattr(resp_cache, "_ACCOUNT_LEVEL_PREFIXES",
                        tuple(resp_cache._ACCOUNT_LEVEL_PREFIXES) + ("backend-api/conversation/",))
    assert resp_cache.is_cache_safe("backend-api/conversation/abc") is False


def test_adding_user_level_path_to_ttls_is_rejected(monkeypatch):
    """往 _TTLS 加一条用户级路径：validate_ttls 抛错，cacheable 不会静默返回 TTL。"""
    monkeypatch.setitem(resp_cache._TTLS, "backend-api/conversation/abc", 30)

    with pytest.raises(ValueError):
        resp_cache.validate_ttls()
    # cacheable 是请求路径上的入口，必须同样拦下（否则用户级响应会被缓存并跨 seed 复用）
    with pytest.raises(ValueError):
        resp_cache.cacheable("backend-api/conversation/abc", "GET")

    # 整表 fail-closed：表里只要有一条非法路径，合法路径也不再被信任（宁可少缓存，不泄漏）
    with pytest.raises(ValueError):
        resp_cache.cacheable("backend-api/models", "GET")


def test_legit_paths_unaffected_by_guardrail():
    """护栏不改变现有三条路径的行为与 TTL。"""
    assert resp_cache.cacheable("backend-api/models", "GET") == 3600
    assert resp_cache.cacheable("backend-api/accounts/check/xyz", "GET") == 300
    assert resp_cache.cacheable("assets/app-abc123.js", "GET") == 86400


def test_adding_unknown_path_to_ttls_is_rejected(monkeypatch):
    """default-deny：新增一条未经判定为账号级的路径同样被拒。"""
    monkeypatch.setitem(resp_cache._TTLS, "backend-api/files/file-abc", 300)
    with pytest.raises(ValueError):
        resp_cache.validate_ttls()


def test_module_import_fails_when_ttls_contains_user_level_path():
    """端到端：把用户级路径加进 _TTLS 会让模块导入直接失败（不是静默泄漏）。

    直接 exec 一份被「改坏」的模块源码，验证文件末尾的 validate_ttls() 在导入时兜住。
    """
    src = pathlib.Path(resp_cache.__file__).read_text(encoding="utf-8")
    anchor = '"assets/": 86400,'
    assert anchor in src  # 锚点被改动时测试要炸，而不是静默跳过
    poisoned = src.replace(
        anchor, anchor + '\n    "backend-api/conversation/abc": 30,')
    assert poisoned != src

    with pytest.raises(ValueError):
        exec(compile(poisoned, "<poisoned resp_cache>", "exec"), {"__name__": "poisoned"})


def test_cache_byte_budget_evicts_oldest_and_skips_oversized(monkeypatch):
    resp_cache.invalidate_all()
    monkeypatch.setattr(resp_cache, '_MAX_BYTES', 8)
    monkeypatch.setattr(resp_cache, '_MAX_ENTRY_BYTES', 6)
    resp_cache.set(('a',), {'content': b'12345'}, 60)
    resp_cache.set(('b',), {'content': b'67890'}, 60)
    assert resp_cache.get(('a',)) is None
    assert resp_cache.get(('b',))['content'] == b'67890'
    resp_cache.set(('large',), {'content': b'1234567'}, 60)
    assert resp_cache.get(('large',)) is None
    resp_cache.invalidate_all()


def test_account_cache_version_ignores_markup_but_tracks_real_context():
    import copy
    base = {'account_id': 'account', 'credential_version': 2, 'build_key': 'build',
            'session': {'account': {'planType': 'plus'}}, 'fingerprint': {'proxy_url': 'exit'}}
    same = {**base, 'revision': 'html-with-new-timestamp'}
    assert resp_cache.account_revision(base) == resp_cache.account_revision(same)
    for key, value in [('account_id','other'), ('credential_version',3), ('build_key','new'),
                       ('session',{'account':{'planType':'pro'}}), ('fingerprint',{'proxy_url':'new'})]:
        changed = copy.deepcopy(base); changed[key] = value
        assert resp_cache.account_revision(base) != resp_cache.account_revision(changed)
