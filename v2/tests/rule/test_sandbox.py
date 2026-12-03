"""沙箱代理的规则层测试。

每一条都对着一次真实事故或一个真实的白屏原因：
  * targetOrigin 没改 → 握手消息被浏览器静默丢弃 → iframe 停在 24px
  * `/assets` 没带前缀 → 资源 404 → 模块不执行 → 白屏
  * 上游漏传 bundle（2026-09-14）→ 没有留档可回放 → 白屏
"""
import asyncio

import pytest

from chatshare import clock
from chatshare.mirror import sandbox
from chatshare.upstream import client
from chatshare.upstream.gate import Gate

FIXED = 1_790_000_000
ORIGIN = "https://plus.chatshare.test"

BOOTSTRAP = (
    b'<html><head><title>sandbox</title>'
    b'<script type="module" crossorigin src="/assets/main-BrxRrRro1.js"></script>'
    b"</head><body></body></html>"
)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def archive(tmp_path):
    return sandbox.Archive(tmp_path / "sandbox_cache")


@pytest.fixture
def fake_upstream(monkeypatch):
    """把出网换成假响应。测的是「什么该留档、什么该回放」，不是 curl_cffi。"""
    calls: list[str] = []

    def _install(status=200, body=BOOTSTRAP, headers=None):
        async def _request(lease, method, url, **kw):
            calls.append(url)
            return client.Upstream(status=status, headers=headers or {
                "content-type": "application/javascript"}, body=body)
        monkeypatch.setattr(sandbox.client, "request", _request)
    _install.calls = calls
    return _install


# ---------------------------------------------------------------- 改写

def test_握手地址换成父页面的origin():
    body = b'window.parent.postMessage({type:"init"},"https://chatgpt.com")'
    out = sandbox.rewrite(body, origin=ORIGIN)
    assert b"https://chatgpt.com" not in out
    assert f'"{ORIGIN}"'.encode() in out


def test_沙箱自报的资源路径带上我们的前缀():
    """不带前缀，浏览器会去站点根找 /assets/…，404 之后模块不执行，白屏。"""
    out = sandbox.rewrite(BOOTSTRAP, origin=ORIGIN)
    assert b'src="/sandbox/assets/main-BrxRrRro1.js"' in out


def test_沙箱主机的绝对地址换成我们自己的入口():
    body = b'import x from "https://web-sandbox.oaiusercontent.com/assets/main.js"'
    out = sandbox.rewrite(body, origin=ORIGIN)
    assert f"{ORIGIN}/sandbox/assets/main.js".encode() in out
    assert b"oaiusercontent.com" not in out


def test_官方域名的绝对资源地址也带上前缀():
    """上游若把 `/assets/…` 写成绝对地址，补前缀这一步同样不能漏——
    漏了浏览器就去站点根找，404 之后模块不执行。"""
    body = b'<script src="https://chatgpt.com/assets/main.js"></script>'
    assert f'src="{ORIGIN}/sandbox/assets/main.js"'.encode() in sandbox.rewrite(body, origin=ORIGIN)


def test_不改没被引号括起来的普通路径文本():
    """`/assets` 出现在正文里（不是资源引用）时不动它，免得把内容改坏。"""
    body = b'{"note":"the /assets directory holds bundles"}'
    assert sandbox.rewrite(body, origin=ORIGIN) == body


def test_etag跟着字节走():
    assert sandbox.etag(b"a") != sandbox.etag(b"b")
    assert sandbox.etag(b"a") == sandbox.etag(b"a")


# ---------------------------------------------------------------- 留档

def test_留档存的是原始字节(archive):
    assert archive.store(sandbox.SANDBOX_HOST, "assets/main.js", BOOTSTRAP, "text/javascript")
    entry = archive.load(sandbox.SANDBOX_HOST, "assets/main.js")
    assert entry.body == BOOTSTRAP
    assert entry.content_type == "text/javascript"


def test_字节没变就不重写(archive):
    archive.store(sandbox.SANDBOX_HOST, "assets/main.js", BOOTSTRAP, "text/javascript")
    assert archive.store(sandbox.SANDBOX_HOST, "assets/main.js", BOOTSTRAP, "text/javascript") is False


def test_空体和超大响应不入库(archive):
    """留档里出现一份空的就是「以为有副本、回放出来是白屏」，比没有更坏。"""
    assert archive.store(sandbox.SANDBOX_HOST, "a.js", b"", "text/javascript") is False
    huge = b"x" * (sandbox.MAX_ENTRY_BYTES + 1)
    assert archive.store(sandbox.SANDBOX_HOST, "b.js", huge, "text/javascript") is False
    assert archive.load(sandbox.SANDBOX_HOST, "b.js") is None


def test_路径穿越写不出存档目录(archive, tmp_path):
    archive.store(sandbox.SANDBOX_HOST, "../../../../etc/passwd", BOOTSTRAP, "text/plain")
    assert not (tmp_path.parent / "etc" / "passwd").exists()
    assert archive.load(sandbox.SANDBOX_HOST, "../../../../etc/passwd").body == BOOTSTRAP


def test_查询串不参与条目身份(db, seed, archive, fake_upstream):
    """引导页对所有人是同一份字节；按查询串分档会让每个用户各存一份。"""
    account = seed()
    fake_upstream(200)
    gate = Gate(db)
    run(sandbox.serve(gate, archive, account_id=account, path="/",
                      query="app=chatgpt&session=aaa", origin=ORIGIN))
    fake_upstream.calls.clear()

    asset = run(sandbox.serve(gate, archive, account_id=account, path="/",
                              query="app=chatgpt&session=bbb", origin=ORIGIN))

    assert fake_upstream.calls == []
    assert asset.body.startswith(b"<html>")


# ---------------------------------------------------------------- 取回与下发

def test_第一次请求去上游取并留档(db, seed, archive, fake_upstream):
    account = seed()
    fake_upstream(200)
    asset = run(sandbox.serve(Gate(db), archive, account_id=account, path="/", origin=ORIGIN))

    assert b"/sandbox/assets/main-BrxRrRro1.js" in asset.body
    assert archive.load(sandbox.SANDBOX_HOST, "/").body == BOOTSTRAP, "留的必须是上游原文"
    assert asset.etag == sandbox.etag(BOOTSTRAP)


def test_留档没过期就不去上游(db, seed, archive, fake_upstream):
    """沙箱资源在 MB 量级，每个用户每次加载都去上游取一遍会把号敲坏。"""
    account = seed()
    fake_upstream(200)
    gate = Gate(db)
    run(sandbox.serve(gate, archive, account_id=account, path="/", origin=ORIGIN))
    fake_upstream.calls.clear()

    run(sandbox.serve(gate, archive, account_id=account, path="/", origin=ORIGIN))
    assert fake_upstream.calls == []


def test_上游漏传文件时回放上一次成功的原文(db, seed, archive, fake_upstream):
    """2026-09-14：上游重新部署沙箱，引导页更新了，同目录的 JS 却没传上去。
    20/20 次请求全 404 → 模块不执行 → 白屏，我们这边一条日志都没有。"""
    account = seed()
    fake_upstream(200)
    gate = Gate(db)
    run(sandbox.serve(gate, archive, account_id=account, path="/", origin=ORIGIN))

    fake_upstream(404, body=b"")
    with clock.frozen(FIXED + sandbox.REFRESH_AFTER + 1):
        asset = run(sandbox.serve(gate, archive, account_id=account, path="/", origin=ORIGIN))

    assert asset.body.startswith(b"<html>")
    assert archive.load(sandbox.SANDBOX_HOST, "/").body == BOOTSTRAP, "错误响应不能覆盖副本"


def test_上游404不进留档(db, seed, archive, fake_upstream):
    account = seed()
    fake_upstream(404, body=b"")
    with pytest.raises(sandbox.SandboxUnavailable):
        run(sandbox.refresh(Gate(db), archive, account_id=account, path="/assets/gone.js"))
    assert archive.load(sandbox.SANDBOX_HOST, "/assets/gone.js") is None


def test_没有留档又取不到就明确报错(db, seed, archive, fake_upstream):
    """不能返回空字节：那才是用户看到的白屏。"""
    account = seed()
    fake_upstream(429, body=b"")
    with pytest.raises(sandbox.SandboxUnavailable):
        run(sandbox.serve(Gate(db), archive, account_id=account, path="/", origin=ORIGIN))
