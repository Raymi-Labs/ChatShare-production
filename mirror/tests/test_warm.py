"""部署后预热边缘缓存。

这一条的价值全在**真机上那 60 秒**（冷启实测 59.9s / 热了 1.9–3.0s），所以这里
只能钉住它的两条纪律：**只取我们自己域名下的东西**（把请求打到别人家去不是预热），
以及**没有签名钥匙时不假装成功**。
"""
from __future__ import annotations

import asyncio

import pytest

from mirror import warm


class _Resp:
    def __init__(self, status=200, text="", size=None):
        self.status_code = status
        self.text = text
        self.content = b"x" * (len(text) if size is None else size)


class _Session:
    """假会话：记下每一个被请求的 URL，按路径给答案。"""

    def __init__(self, page: str, status: int = 200):
        self.page = page
        self.status = status
        self.asked: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, **kwargs):
        self.asked.append(url)
        if url.rstrip("/") == "https://chat.chatshare.tv":
            return _Resp(self.status, self.page)
        return _Resp(200, "asset")


@pytest.fixture
def session(monkeypatch):
    page = ('<script src="/cdn/app.js"></script>'
            '<link href="https://chat.chatshare.tv/cdn/app.css">'
            '<img src="https://dil.chatshare.tv/runner/x.png">'
            '<script src="https://cdn.openai.com/third-party.js"></script>'
            '<img src="https://images.openai.com/not-ours.png">')
    fake = _Session(page)
    monkeypatch.setattr(warm.curl, "AsyncSession", lambda **kw: fake)
    monkeypatch.setattr(warm, "_key", lambda: b"k")
    return fake


def test_只取我们自己域名下的东西(session):
    """上游的 CDN 与图床**不许**被请求：预热是我们和边缘之间的事，
    把请求打到别人家里去不是它该做的事（而且那些主机在别人家的配额里）。"""
    asyncio.run(warm.warm("https://chat.chatshare.tv", "acc-1", "seat-1"))
    others = [u for u in session.asked if "chatshare.tv" not in u]
    assert others == [], others
    assert any("/cdn/app.js" in u for u in session.asked), "同源相对路径也要取"
    assert any("dil.chatshare.tv" in u for u in session.asked), "渲染器的也要取"


def test_没有签名钥匙时直说不做(session, monkeypatch, capsys):
    """在笔记本上签出来的票是无效的（钥匙只在容器里）。静默地跑一趟、
    打出一堆 401，会让人以为预热心跳了——而边缘其实一点没热。"""
    monkeypatch.setattr(warm, "_key", lambda: None)
    got = asyncio.run(warm.warm("https://chat.chatshare.tv", "acc-1", "seat-1"))
    assert got == 0
    assert "没有签名钥匙" in capsys.readouterr().out
    assert session.asked == [], "说了不做就不该发请求"


def test_页面不是_200_就停下来说清楚(monkeypatch, capsys):
    fake = _Session("<html></html>", status=401)
    monkeypatch.setattr(warm.curl, "AsyncSession", lambda **kw: fake)
    monkeypatch.setattr(warm, "_key", lambda: b"k")
    got = asyncio.run(warm.warm("https://chat.chatshare.tv", "acc-1", "seat-1"))
    assert got == 0
    assert "不是 200" in capsys.readouterr().out
    assert fake.asked == ["https://chat.chatshare.tv/"], "只该试过页面那一条"


def test_票据值不进输出(monkeypatch, session, capsys):
    """票据是凭据：它进了输出就等于进了任何能看到这份输出的地方。

    做法是**换一个一眼认得出的票值**（真签名值长得也像随机串，但那不重要——
    要钉的是「有没有把它打出来」这件事本身）。
    """
    monkeypatch.setattr(warm, "issue_pass",
                        lambda key, account_id, seat, ends_at: ("SECRET-PASS-VALUE", 60))
    asyncio.run(warm.warm("https://chat.chatshare.tv", "acc-1", "seat-1"))
    out = capsys.readouterr().out
    assert "SECRET-PASS-VALUE" not in out, out
