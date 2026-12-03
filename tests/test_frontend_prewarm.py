"""前端模板后台预热：让用户请求永远命中，而不是回来先等一次回源。

背景（2026-09-13 实测）：模板只在该用户**自己的请求**打到它时才刷新，因此闲置超过
``TEMPLATE_TTL``（60s）的用户回来要付一次冷取回源 —— 经代理拉 ~550KB 官方 HTML，
3.54s；命中缓存 0.02s。用户感受到的「加载慢」就是它。

刻意不用「拉长 TTL」解决：模块 docstring 写明动态状态 60 秒过期，下发过期 HTML 是
拿正确性换速度。预热把「谁付这次回源」从用户挪到后台，新鲜度语义不变。

本文件钉死预热的**边界**，因为它的失败形态是「悄悄变成一台对着上游猛打的机器」：
只碰已缓存的条目、只碰近期活跃的 Seed、单轮有上限、失败不中断。
"""
import time

import pytest

import gateway.frontend_sync as fs


@pytest.fixture(autouse=True)
def _isolate_cache(monkeypatch):
    """每个用例一份空缓存，且不动真实的 _static_shell_cache；抖动归零让用例秒级跑完。"""
    monkeypatch.setattr(fs, "_template_cache", {})
    monkeypatch.setattr(fs, "_PREWARM_JITTER_SECONDS", 0.0)
    yield


def _entry(age, idle=0, token="sess-abc", access="eyJhbGciOiJIUzI1NiJ9.payload.sig", fp=None):
    now = time.monotonic()
    return {
        "req_token": token,
        "session": {"accessToken": access},
        "fingerprint": fp if fp is not None else {"proxy_url": None},
        "at": now - age,
        "last_used": now - idle,
        "account_id": "acct",
        "context_hash": "h",
        "html": "<html></html>",
    }


def _install(entries):
    """entries: {key: entry}"""
    fs._template_cache.update(entries)


@pytest.mark.asyncio
async def test_prewarm_uses_current_egress_after_proxy_repair(monkeypatch):
    from chatgpt import fp
    monkeypatch.setattr(fp, 'get_fp', lambda token: {'proxy_url': 'repaired'})
    calls = []
    async def fetch(token, access, fingerprint, **kwargs):
        calls.append(fingerprint)
    monkeypatch.setattr(fs, 'get_frontend_template', fetch)
    _install({'k': _entry(age=100, fp={'proxy_url': 'retired'})})
    await fs.warm_cached_frontends()
    assert calls == [{'proxy_url': 'repaired'}]


@pytest.mark.asyncio
async def test_verification_uses_current_egress_after_proxy_repair(monkeypatch):
    import hashlib
    from chatgpt import fp
    monkeypatch.setattr(fp, 'get_fp', lambda token: {'proxy_url': 'repaired'})
    monkeypatch.setattr(fs, '_access_token_current', lambda token: True)
    entry = _entry(age=100, fp={'proxy_url': 'retired'})
    _install({hashlib.sha256(entry['req_token'].encode()).hexdigest(): entry})
    calls = []
    async def refresh(token, access, fingerprint, **kwargs):
        calls.append(fingerprint)
        return entry
    monkeypatch.setattr(fs, 'refresh_cached_frontend', refresh)
    await fs.verified_access_token(entry['req_token'])
    assert calls == [{'proxy_url': 'repaired'}]


@pytest.mark.asyncio
async def test_stale_recently_used_entry_is_warmed(monkeypatch):
    calls = []

    async def fake(req_token, access_token, fingerprint, **kwargs):
        calls.append((req_token, kwargs))
        return "<html>fresh</html>"

    monkeypatch.setattr(fs, "get_frontend_template", fake)
    _install({"k1": _entry(age=fs._PREWARM_AFTER_SECONDS + 1)})

    result = await fs.warm_cached_frontends()

    assert calls == [("sess-abc", {"prewarm": True})], (
        "过期且近期活跃的条目必须被预热，且走 prewarm 而不是 refresh —— "
        "后者会每分钟替每个活跃账号向上游要一次 NextAuth 续期，形状太规律")
    assert result["warmed"] == 1


@pytest.mark.asyncio
async def test_fresh_entry_is_left_alone(monkeypatch):
    calls = []

    async def fake(*a, **k):
        calls.append(a)
        return ""

    monkeypatch.setattr(fs, "get_frontend_template", fake)
    _install({"k1": _entry(age=fs._PREWARM_AFTER_SECONDS - 5)})

    result = await fs.warm_cached_frontends()

    assert calls == [], "还新鲜的条目不该被打上游"
    assert result["warmed"] == 0


@pytest.mark.asyncio
async def test_idle_seed_is_not_prewarmed(monkeypatch):
    """半小时没人用的 Seed 不再替他回源 —— 否则预热会变成长期上游噪声。"""
    calls = []

    async def fake(*a, **k):
        calls.append(a)
        return ""

    monkeypatch.setattr(fs, "get_frontend_template", fake)
    _install({"k1": _entry(age=100, idle=fs._PREWARM_IDLE_CUTOFF_SECONDS + 1)})

    result = await fs.warm_cached_frontends()

    assert calls == []
    assert result["warmed"] == 0


@pytest.mark.asyncio
async def test_entries_without_req_token_are_skipped(monkeypatch):
    """预热不负责建缓存：没有凭据的条目直接跳过，而不是猜测。"""
    calls = []

    async def fake(*a, **k):
        calls.append(a)
        return ""

    monkeypatch.setattr(fs, "get_frontend_template", fake)
    entry = _entry(age=100)
    entry.pop("req_token")
    _install({"k1": entry})

    assert (await fs.warm_cached_frontends())["warmed"] == 0
    assert calls == []


@pytest.mark.asyncio
async def test_single_tick_is_bounded(monkeypatch):
    """单轮回源有上限：一次 tick 不能把所有过期条目一起打向上游。"""
    calls = []

    async def fake(*a, **k):
        calls.append(a)
        return ""

    monkeypatch.setattr(fs, "get_frontend_template", fake)
    _install({f"k{i}": _entry(age=100) for i in range(10)})

    result = await fs.warm_cached_frontends()

    assert len(calls) == fs._PREWARM_MAX_PER_TICK
    assert result["considered"] == 10
    assert result["warmed"] == fs._PREWARM_MAX_PER_TICK


@pytest.mark.asyncio
async def test_one_failure_does_not_stop_the_rest(monkeypatch):
    """一个账号的官网会话出问题，不能让整轮预热停摆。"""
    seen = []

    async def fake(req_token, *a, **k):
        seen.append(req_token)
        if req_token == "sess-bad":
            raise fs.FrontendSessionError("Website session is missing")
        return ""

    monkeypatch.setattr(fs, "get_frontend_template", fake)
    _install({
        "k1": _entry(age=100, token="sess-bad"),
        "k2": _entry(age=100, token="sess-good"),
    })

    result = await fs.warm_cached_frontends()

    assert sorted(seen) == ["sess-bad", "sess-good"], "失败者之后仍要继续"
    assert result["failed"] == 1
    assert result["warmed"] == 1


@pytest.mark.asyncio
async def test_warming_uses_the_stored_fingerprint(monkeypatch):
    """预热必须复用该条目原有的出口，不能给账号换代理（那会破坏粘性绑定）。"""
    seen = {}

    async def fake(req_token, access_token, fingerprint, **kwargs):
        seen["fp"] = fingerprint
        seen["access"] = access_token
        return ""

    monkeypatch.setattr(fs, "get_frontend_template", fake)
    _install({"k1": _entry(age=100, fp={"proxy_url": "socks5h://example:1080", "impersonate": "chrome124"})})

    await fs.warm_cached_frontends()

    assert seen["fp"]["impersonate"] == "chrome124"
    assert seen["access"].startswith("eyJ"), "要用条目里那次已验证的 access token"


@pytest.mark.asyncio
async def test_warming_does_not_invent_user_activity(monkeypatch):
    """后台刷新不是用户访问；不能让闲置账号永久循环预热。"""
    async def fake(*a, **k):
        return ""

    monkeypatch.setattr(fs, "get_frontend_template", fake)
    entry = _entry(age=100, idle=fs._PREWARM_IDLE_CUTOFF_SECONDS - 60)
    _install({"k1": entry})
    before = entry["last_used"]

    await fs.warm_cached_frontends()

    assert fs._template_cache["k1"]["last_used"] == before


async def test_stable_account_aliases_are_prewarmed_once(monkeypatch):
    calls = []

    async def fake(req_token, *args, **kwargs):
        calls.append(req_token)
        return '<html>fresh</html>'

    monkeypatch.setattr(fs, 'get_frontend_template', fake)
    entry = {**_entry(age=50), 'stable_account_id': 'one-inventory-account'}
    _install({'old-key': entry, 'current-key': dict(entry)})
    result = await fs.warm_cached_frontends()
    assert calls == ['sess-abc']
    assert result == {'considered': 1, 'warmed': 1, 'failed': 0}


async def test_missing_access_cannot_take_all_prewarm_slots(monkeypatch):
    _install({f'bad{i}': _entry(age=100, access='') for i in range(5)})
    _install({'usable': _entry(age=50, token='sess-good')})
    calls = []
    async def fetch(token, *args, **kwargs):
        calls.append(token)
        return 'html'
    monkeypatch.setattr(fs, 'get_frontend_template', fetch)
    assert (await fs.warm_cached_frontends())['warmed'] == 1
    assert calls == ['sess-good']
