"""上游把一方 widget 的运行时依赖弄丢时，我们不该跟着白屏。

Measured 2026-09-14. 深度研究那个 widget 是**一方生态组件**，它的沙箱文档由网关在运行时
取自上游 ``web-sandbox.oaiusercontent.com``。当天 09:44:03–09:44:08 UTC 上游重新部署了
该沙箱：引导页与 ``main-foMHhJws.css`` 都更新到最新，**同目录的 ``main-BrxRrRro1.js``
却没传上去** —— 20/20 次 cache-busted 新鲜请求全部 ``404 BlobNotFound``。引导页里那句
``<script type="module" src="/assets/main-BrxRrRro1.js">`` 于是加载失败，沙箱不渲染、
不握手，iframe 停在 24px。

它当时**不可观测**：我们这一侧没有一行日志，浏览器那侧没有一条异常，看上去就像「深度研究
莫名其妙不显示了」。所以这一层要盯住四件事：

* 上游坏掉时，回放我们自己上次成功留档的那一份（不是上游的，也不是错误页）；
* 留档存的是**上游原文**，回放时用**这一次请求**的站点域名重新改写 —— 否则回放出去的
  JS 里握手 targetOrigin 会指回 ``https://chatgpt.com``，消息被浏览器当跨源丢掉；
* connector 主机与 `/sandbox/` 两条路由共用同一份原文（路径归一到同一处），所以**绝不能**
  把 A 路由改写过的字节喂给 B 路由 —— 这一条正是第一版实现踩到的坑，测试钉住它；
* 上游的错误绝不入库，也不再继承 ETag/缓存头 —— 否则上游修好之后，我们自己的边缘
  还会继续分发那份错误应答。
"""

import asyncio
import http.server
import threading

import pytest
from fastapi import Request

from gateway import reverseProxy, sandbox_cache
from utils import resp_cache


@pytest.fixture(autouse=True)
def _no_memory_cache():
    """每个用例都从冷缓存开始。

    `assets/` 在 `resp_cache` 里是 24h TTL 的（见 utils/resp_cache.py 的 ``_TTLS``），
    不清掉的话第二次调用会被**内存缓存**满足，于是「上游 404 → 回放磁盘留档」这条断言
    会因为一个不相干的原因通过 —— 绿的，但没测到东西。
    """
    resp_cache.invalidate_all()
    yield
    resp_cache.invalidate_all()


# ---------------------------------------------------------------------------
# 存储层
# ---------------------------------------------------------------------------

@pytest.fixture
def store_root(tmp_path, monkeypatch):
    root = tmp_path / "sandbox_cache"
    monkeypatch.setattr(sandbox_cache, "CACHE_ROOT", str(root))
    return root


def test_a_stored_entry_comes_back_whole(store_root):
    assert sandbox_cache.store("https://up.example", "assets/a.js", "body{}", "application/javascript")
    entry = sandbox_cache.load("https://up.example", "assets/a.js")

    assert entry["content"] == "body{}"
    assert entry["content_type"] == "application/javascript"
    assert entry["stored_at"] > 0


def test_the_bootstrap_page_can_be_stored_under_the_empty_path(store_root):
    """引导页的请求路径就是主机根，留档键是空串 —— 空路径不能被当成「没有」丢掉。"""
    assert sandbox_cache.store("https://up.example", "", "<title>sandbox</title>", "text/html")
    assert sandbox_cache.load("https://up.example", "")["content"] == "<title>sandbox</title>"


def test_binary_content_comes_back_as_bytes(store_root):
    """JS/CSS 走文本支，但上游哪天在这台主机上回一张图片就不该被编码坏掉。"""
    sandbox_cache.store("https://up.example", "assets/a.png", b"\x89PNG\r\n", "image/png")
    assert sandbox_cache.load("https://up.example", "assets/a.png")["content"] == b"\x89PNG\r\n"


def test_unchanged_bytes_are_not_rewritten(store_root):
    """每个用户每次 iframe 启动、以及每一轮预热都会走到这里，逐字节相同就别动磁盘。"""
    assert sandbox_cache.store("https://up.example", "assets/a.js", "same", "text/javascript") is True
    assert sandbox_cache.store("https://up.example", "assets/a.js", "same", "text/javascript") is False
    assert sandbox_cache.store("https://up.example", "assets/a.js", "changed", "text/javascript") is True
    assert sandbox_cache.load("https://up.example", "assets/a.js")["content"] == "changed"


def test_an_oversized_entry_is_refused(store_root, monkeypatch):
    monkeypatch.setattr(sandbox_cache, "MAX_ENTRY_BYTES", 8)
    assert sandbox_cache.store("https://up.example", "assets/big.js", "x" * 64, "text/javascript") is False
    assert sandbox_cache.load("https://up.example", "assets/big.js") is None


def test_a_missing_entry_is_not_an_error(store_root):
    assert sandbox_cache.load("https://up.example", "assets/never.js") is None


def test_the_entry_file_never_leaves_the_cache_directory(store_root):
    """`path` 来自请求，所以文件名不能与它有任何字面关系。"""
    sandbox_cache.store("https://up.example", "../../../../etc/passwd", "x", "text/plain")

    written = list(store_root.iterdir())
    assert written, "the entry should exist"
    assert all(p.parent == store_root for p in written)
    assert not any(".." in p.name or "passwd" in p.name for p in written)


def test_stored_paths_reports_what_is_held_for_one_upstream(store_root):
    """运营侧要能问出「我们手上到底有哪几个资源」，而不是去翻哈希文件名。"""
    sandbox_cache.store("https://up.example", "", "<html>", "text/html")
    sandbox_cache.store("https://up.example", "assets/a.js", "js", "text/javascript")
    sandbox_cache.store("https://other.example", "assets/b.js", "js", "text/javascript")

    assert sandbox_cache.stored_paths("https://up.example") == ["", "assets/a.js"]


# ---------------------------------------------------------------------------
# 路由层：上游坏掉的那一刻
# ---------------------------------------------------------------------------

_SHELL = (b'<!doctype html><html><head><title>sandbox</title>'
          b'<script type="module" src="/assets/main-abc.js"></script>'
          b'<link rel="stylesheet" href="/assets/main-abc.css"></head><body></body></html>')


class _FlakySandboxUpstream(http.server.BaseHTTPRequestHandler):
    """上游沙箱的替身，可以被切成 2026-09-14 那个状态：引导页在、bundle 没了。"""

    def do_GET(self):
        if getattr(self.server, "fail", False):
            body = (b'<?xml version="1.0" encoding="utf-8"?><Error><Code>BlobNotFound</Code>'
                    b'<Message>The specified blob does not exist.</Message></Error>')
            self.send_response(404)
            self.send_header("Content-Type", "application/xml")
        else:
            if self.path.startswith("/assets/"):
                # 上游 bundle 里的握手 targetOrigin 是个字面量，改写断言靠它才有意义。
                body = (b'window.parent.postMessage({type:"init"},"https://chatgpt.com")'
                        + getattr(self.server, "js_suffix", b""))
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript")
            else:
                body = _SHELL
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=2592000")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def flaky_sandbox(monkeypatch):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FlakySandboxUpstream)
    server.fail = False
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(reverseProxy, "ECOSYSTEM_SANDBOX_BASE_URL", f"http://127.0.0.1:{server.server_address[1]}")
    yield server
    server.shutdown()


def _call(host, path, extra_headers=()):
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    request = Request({
        "type": "http", "http_version": "1.1", "method": "GET", "scheme": "https",
        "path": path, "raw_path": path.encode(), "query_string": b"app=chatgpt&locale=en-US",
        "headers": [(b"host", host.encode()), (b"user-agent", b"pytest")] + list(extra_headers),
        "client": ("127.0.0.1", 51234), "server": ("chatshare.tv", 443), "root_path": "",
    }, receive)
    return asyncio.run(reverseProxy.chatgpt_reverse_proxy(request, path.lstrip("/")))


CONNECTOR = "connector-openai-deep-research.chatshare.tv"
SITE = "chatshare.tv"


def test_a_successful_asset_fetch_leaves_a_copy(flaky_sandbox, store_root):
    response = _call(CONNECTOR, "/assets/main-abc.js")

    assert response.status_code == 200
    assert response.headers["x-sandbox-cache"] == "stored"
    entry = sandbox_cache.load(reverseProxy.ECOSYSTEM_SANDBOX_BASE_URL, "assets/main-abc.js")
    assert entry is not None
    # 留档里必须是**上游原文**：改写发生在下发与回放的那一刻，不是存储的时候。
    assert entry["content"] == 'window.parent.postMessage({type:"init"},"https://chatgpt.com")'


def test_the_sandbox_survives_the_upstream_losing_the_bundle(flaky_sandbox, store_root):
    """2026-09-14 的事故本身：bundle 404，widget 仍然拿得到它该拿的那份字节。"""
    good = _call(CONNECTOR, "/assets/main-abc.js")
    assert good.status_code == 200

    flaky_sandbox.fail = True
    resp_cache.invalidate_all()          # 冷掉内存缓存，逼出「上游真不可用」这一条路
    response = _call(CONNECTOR, "/assets/main-abc.js")

    assert response.status_code == 200
    assert response.headers["x-sandbox-cache"] == "replayed"
    assert response.body == good.body, "回放的必须是上次成功下发的那一份字节"
    # 而且那份字节是**改写后**的：握手 targetOrigin 落在站点域名上，不是上游字面量。
    assert b'"https://chatshare.tv"' in response.body
    assert b"chatgpt.com" not in response.body


def test_the_two_sandbox_routes_rewrite_the_shared_copy_their_own_way(flaky_sandbox, store_root):
    """两条路由共用一份上游原文，但改写不同 —— 绝不能把 A 的字节喂给 B。

    connector 主机把沙箱挂在主机根上，资源引用保持根相对；`/sandbox/` 路由下资源挂在
    `/sandbox/assets/` 下，引用必须补前缀。第一版实现存的是**下发字节**且用
    (base, site_host, path) 做键，两条路由会算出同一个键却互相喂错的变体：connector 页面
    会拿到 `/sandbox/assets/...`，在那里 404。存原文 + 回放时改写从结构上消掉了它。
    """
    _call(CONNECTOR, "/")                      # 留档引导页原文
    flaky_sandbox.fail = True
    resp_cache.invalidate_all()

    connector = _call(CONNECTOR, "/")
    assert connector.status_code == 200
    assert connector.headers["x-sandbox-cache"] == "replayed"
    assert b'src="/assets/main-abc.js"' in connector.body
    assert b"/sandbox/assets" not in connector.body

    resp_cache.invalidate_all()
    # 走 `/cdn/sandbox/` 而不是 `/sandbox/`：后者是登录用户页面里的 sentinel 拉的，匿名会
    # 401（既有行为，与本用例无关）；`cdn/` 前缀让它落进静态资源早退支，因此匿名可达，
    # 而 `sandbox_asset_prefix` 与 `/sandbox/` 完全相同 —— 这才是本用例要钉的那一个变量。
    sandbox = _call(SITE, "/cdn/sandbox/")
    assert sandbox.status_code == 200
    assert sandbox.headers["x-sandbox-cache"] == "replayed"
    assert b'src="/sandbox/assets/main-abc.js"' in sandbox.body


def test_an_upstream_error_is_returned_uncached_when_there_is_no_copy(flaky_sandbox, store_root):
    """没有留档时不许假装成功，也不许让这份错误被任何中间缓存留下来。"""
    flaky_sandbox.fail = True
    response = _call(CONNECTOR, "/assets/main-abc.js")

    assert response.status_code == 404
    assert response.headers["x-sandbox-cache"] == "miss"
    assert response.headers["cache-control"] == "no-store"
    assert "etag" not in response.headers, "留了 ETag 就等于把上游的错误授权给自己继续分发"
    assert b"BlobNotFound" in response.body


def test_an_upstream_error_is_never_stored_as_content(flaky_sandbox, store_root):
    flaky_sandbox.fail = True
    _call(CONNECTOR, "/assets/main-abc.js")

    assert sandbox_cache.load(reverseProxy.ECOSYSTEM_SANDBOX_BASE_URL, "assets/main-abc.js") is None


def test_without_a_copy_the_widget_really_does_lose_the_bundle(flaky_sandbox, store_root, monkeypatch):
    """反证：承重的是那份留档，不是别的什么东西。

    「修好了」和「恰好蒙对」在绿测试里长得一样，所以这里把留档能力拆掉，确认同一串操作
    确实会退回 2026-09-14 那个状态 —— 上游 bundle 没了，widget 就拿不到字节。
    """
    monkeypatch.setattr(sandbox_cache, "MAX_ENTRY_BYTES", 0)   # 留档能力失效

    assert _call(CONNECTOR, "/assets/main-abc.js").status_code == 200   # 上游好着，照常下发
    flaky_sandbox.fail = True
    resp_cache.invalidate_all()

    assert _call(CONNECTOR, "/assets/main-abc.js").status_code == 404


# ---------------------------------------------------------------------------
# 可缓存性：字节由我们定，而客户端我们够不着
# ---------------------------------------------------------------------------

def test_a_served_asset_must_not_be_reusable_from_a_client_cache(flaky_sandbox, store_root):
    """把字节钉在客户端缓存里，等于让一部分用户静默白屏、而我们无从修复。

    2026-09-14 晚实测：同一个 URL 下浏览器缓存里躺着一份 87,226 字节的**旧改写**（握手
    targetOrigin 指向 connector 主机），我们当时在下发 87,195 字节的当前改写 —— 差 31
    字节，正好是两个字符串的长度差。跑的是旧那份，init 被浏览器按 targetOrigin 静默丢弃，
    widget 停在 24px 且全程无日志。Cloudflare 的 Browser Cache TTL 会把 `no-cache` 改写成
    `public, max-age=14400`，所以「复用前必须校验」在浏览器那一侧根本不发生。
    """
    response = _call(CONNECTOR, "/assets/main-abc.js")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"


def test_the_bootstrap_page_is_never_reusable_either(flaky_sandbox, store_root):
    """引导页是入口：它一旦被钉住，就会一直引用被钉住的 bundle，链条自己闭合。"""
    response = _call(CONNECTOR, "/")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"


def test_a_client_holding_an_older_rewrite_is_not_told_it_is_still_good(flaky_sandbox, store_root):
    """存量受害者的自愈通道：手里是旧副本的客户端来校验时，必须拿到新体而不是 304。

    这是我们唯一能对已经缓存了旧字节的浏览器做的事 —— 够不着它的缓存，只能保证它下次
    来问的时候答案是对的。
    """
    first = _call(CONNECTOR, "/assets/main-abc.js")
    old_etag = first.headers["etag"]

    flaky_sandbox.js_suffix = b"  // a later build"
    # `assets/` 在 resp_cache 里是 24h TTL 的，不清掉第二次会命中内存缓存、从而测不到
    # 「字节变了之后 ETag 必须跟着变」这件事。
    resp_cache.invalidate_all()
    second = _call(CONNECTOR, "/assets/main-abc.js",
                   extra_headers=((b"if-none-match", old_etag.encode()),))

    assert second.status_code == 200, "旧副本不能被判成仍然有效"
    assert second.headers["etag"] != old_etag
    assert b"a later build" in second.body
