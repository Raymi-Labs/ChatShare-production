"""预热：让「我们手上有一份」在任何故障之前就成立。

2026-09-14 那次事故真正难堪的地方不是上游漏传了 JS，而是我们**无从回放** —— 留档是空的。
它是空的，因为它只在「上游成功下发过一次」时才学，而容器重启之后、上游崩掉之前，未必有人
成功加载过 widget。等故障发生再去取，取不到；去翻客户端缓存，也翻不到：我们自己下的
`no-cache` 让客户端每次复用都回源校验，上游的 404 一到，正文就被客户端丢掉了。

所以留档必须主动预热。这里钉住三件事：引导页引用的资源要按**请求路径的写法**归一
（`assets/x.js`，不是 `/assets/x.js`，否则存了也查不到）；一轮失败不能覆盖手上那份好的；
预热开关跟着网关走，关掉时要说明而不是静默。
"""

import asyncio

import pytest

from gateway import reverseProxy, sandbox_cache, sandbox_warm

SHELL = ('<!doctype html><html><head><title>sandbox</title>'
         '<script type="module" crossorigin src="/assets/main-a.js"></script>'
         '<link rel="stylesheet" crossorigin href="/assets/main-a.css"></head><body></body></html>')


@pytest.fixture
def store_root(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_cache, "CACHE_ROOT", str(tmp_path / "sandbox_cache"))
    return tmp_path / "sandbox_cache"


@pytest.fixture
def base(monkeypatch):
    """把两条沙箱路由共同的上游指到一个假的上游上。"""
    value = "https://sandbox.test"
    monkeypatch.setattr(reverseProxy, "ECOSYSTEM_SANDBOX_BASE_URL", value)
    return value


@pytest.fixture
def upstream(monkeypatch):
    """按路径配置假上游的响应；未配置的路径一律 404。"""
    served = {"": (200, SHELL, "text/html"),
              "assets/main-a.js": (200, "js-body", "application/javascript"),
              "assets/main-a.css": (200, "css-body", "text/css")}

    async def _fetch(base_url, path):
        return served.get(path, (404, "", "text/plain"))

    monkeypatch.setattr(sandbox_warm, "_fetch", _fetch)
    return served


# ---------------------------------------------------------------------------
# 引导页里到底引用了什么
# ---------------------------------------------------------------------------

def test_it_reads_both_script_and_link_references():
    assert sandbox_warm.referenced_assets(SHELL) == ["assets/main-a.js", "assets/main-a.css"]


def test_paths_are_normalised_the_way_requests_arrive():
    """引导页写 `/assets/x.js`，而 connector 主机的请求路径是 `assets/x.js`（无前导斜杠）。

    归一化对不上，就等于预热存了、故障时查不到 —— 存了个寂寞。
    """
    (only,) = sandbox_warm.referenced_assets('<script src="/assets/main-a.js"></script>')
    assert only == "assets/main-a.js"
    assert not only.startswith("/")


def test_it_dedupes_and_keeps_the_order_of_first_appearance():
    shell = ('<script src="/assets/b.js"></script><link href="/assets/a.css">'
             '<script src="/assets/b.js"></script>')
    assert sandbox_warm.referenced_assets(shell) == ["assets/b.js", "assets/a.css"]


@pytest.mark.parametrize("shell", [
    "",
    None,
    '<script src="https://cdn.example/assets/x.js"></script>',   # 绝对 URL，不是本机资源
    '<img src="/images/x.png">',                                 # 不在 /assets 下
])
def test_anything_that_is_not_a_root_relative_asset_is_ignored(shell):
    assert sandbox_warm.referenced_assets(shell) == []


# ---------------------------------------------------------------------------
# 一轮预热做什么
# ---------------------------------------------------------------------------

def test_a_round_stores_the_shell_and_every_asset_it_references(store_root, base, upstream):
    summary = asyncio.run(sandbox_warm.warm_once(reason="test"))

    assert summary["stored"] == 2 and summary["failed"] == []
    assert sandbox_cache.load(base, "")["content"] == SHELL
    assert sandbox_cache.load(base, "assets/main-a.js")["content"] == "js-body"
    assert sandbox_cache.load(base, "assets/main-a.css")["content"] == "css-body"


def test_the_shell_itself_is_stored_at_the_empty_path(store_root, base, upstream):
    """主机根的请求路径就是空串；预热和请求路径必须用同一个键，否则回放查不到。"""
    asyncio.run(sandbox_warm.warm_once(reason="test"))

    assert sandbox_cache.stored_paths(base) == ["", "assets/main-a.css", "assets/main-a.js"]


def test_a_second_round_stores_nothing_new(store_root, base, upstream):
    """每 6 小时跑一轮，字节没变就不该反复落盘。"""
    asyncio.run(sandbox_warm.warm_once(reason="test"))
    again = asyncio.run(sandbox_warm.warm_once(reason="test"))

    assert again["stored"] == 0 and again["failed"] == []


def test_a_failed_shell_fetch_leaves_what_we_have_alone(store_root, base, upstream):
    """上游此刻取不到就什么都不做 —— 覆盖手上那份好的才是真正的损失。"""
    asyncio.run(sandbox_warm.warm_once(reason="test"))
    good = sandbox_cache.load(base, "")["content"]

    upstream[""] = (500, "boom", "text/plain")
    summary = asyncio.run(sandbox_warm.warm_once(reason="test"))

    assert summary["shell"] == 0
    assert sandbox_cache.load(base, "")["content"] == good


def test_one_missing_asset_does_not_stop_the_others(store_root, base, upstream):
    """2026-09-14 就是「引导页在、某一个 bundle 不在」：剩下的照存，缺的记下来。"""
    upstream["assets/main-a.js"] = (404, "", "application/xml")

    summary = asyncio.run(sandbox_warm.warm_once(reason="test"))

    assert summary["stored"] == 1
    assert summary["failed"] == ["assets/main-a.js:404"]
    assert sandbox_cache.load(base, "assets/main-a.js") is None
    assert sandbox_cache.load(base, "assets/main-a.css") is not None


def test_a_throwing_asset_is_reported_not_raised(store_root, base, upstream, monkeypatch):
    async def _fetch(base_url, path):
        if path == "assets/main-a.js":
            raise ConnectionResetError("upstream dropped")
        return upstream[path]

    monkeypatch.setattr(sandbox_warm, "_fetch", _fetch)
    summary = asyncio.run(sandbox_warm.warm_once(reason="test"))

    assert summary["failed"] == ["assets/main-a.js:ConnectionResetError"]


def test_an_unreachable_upstream_does_not_raise(store_root, base, monkeypatch):
    async def _fetch(base_url, path):
        raise ConnectionRefusedError("no route")

    monkeypatch.setattr(sandbox_warm, "_fetch", _fetch)
    summary = asyncio.run(sandbox_warm.warm_once(reason="test"))

    assert summary["stored"] == 0 and summary["shell"] == 0


# ---------------------------------------------------------------------------
# 开关
# ---------------------------------------------------------------------------

async def test_nothing_is_scheduled_when_the_gateway_is_off(store_root, monkeypatch):
    monkeypatch.setattr(sandbox_warm.configs, "enable_gateway", False)
    before = len(asyncio.all_tasks())

    sandbox_warm.start_warmup()

    assert len(asyncio.all_tasks()) == before


async def test_a_loop_is_scheduled_when_the_gateway_is_on(store_root, monkeypatch):
    monkeypatch.setattr(sandbox_warm.configs, "enable_gateway", True)
    before = len(asyncio.all_tasks())

    sandbox_warm.start_warmup()

    assert len(asyncio.all_tasks()) == before + 1
    for task in asyncio.all_tasks():
        if task is not asyncio.current_task():
            task.cancel()
