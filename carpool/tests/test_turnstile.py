"""Turnstile：什么时候放行、什么时候拒。

这一份**不打外网**。`_post` 被换成一个假的——真打的话，这几条测试既慢
又不确定，而它们的错误答案会让注册链路在 CI 里随机变红。真机验收那一步
才打真的。

三种失败方向要分清，因为它们的安全含义完全不同：

    没配密钥      放行（但启动日志里看得见）
    令牌不对/为空 拒
    问不到结果    拒（fail closed）
"""
from __future__ import annotations

import dataclasses

import pytest
from carpool.config import settings

from carpool import turnstile


@pytest.fixture
def configured(monkeypatch):
    """把这一组测试放在「密钥配好了」的世界里。"""
    monkeypatch.setattr(turnstile, "settings", dataclasses.replace(
        settings, turnstile_site="0xSITE", turnstile_secret="0xSECRET",
        public_origin="https://chat.example.com"))
    return turnstile


@pytest.fixture
def asked(monkeypatch):
    """拦下 siteverify，把请求体记下来。"""
    seen: list[dict] = []

    async def fake(payload):
        seen.append(payload)
        return {"success": True, "hostname": "chat.example.com"}

    monkeypatch.setattr(turnstile, "_post", fake)
    return seen


async def test_没配密钥时放行(monkeypatch):
    """配了才能生效的那种做法有一个致命的失败形态：环境变量少一个，
    全站注册立刻不能用，而页面上写的是「人机验证没通过」。"""
    monkeypatch.setattr(turnstile, "settings", dataclasses.replace(
        settings, turnstile_site="", turnstile_secret=""))
    assert not turnstile.enabled()
    assert await turnstile.verify("") is True


async def test_配了密钥但没带令牌就拒_而且不发请求(configured, asked):
    """空令牌不该让 Cloudflare 白跑一趟，而它一定不会成功。"""
    assert await configured.verify("") is False
    assert asked == []


async def test_验证通过就放行(configured, asked):
    assert await configured.verify("tok", "1.2.3.4") is True
    assert asked[0]["response"] == "tok"
    assert asked[0]["secret"] == "0xSECRET"
    assert asked[0]["remoteip"] == "1.2.3.4"


async def test_没拿到IP就不传(configured, asked):
    assert await configured.verify("tok") is True
    assert "remoteip" not in asked[0]


async def test_Cloudflare说不通过就不通过(configured, monkeypatch):
    async def nope(payload):
        return {"success": False, "error-codes": ["invalid-input-response"]}

    monkeypatch.setattr(turnstile, "_post", nope)
    assert await configured.verify("tok") is False


async def test_问不到结果时拒绝(configured, monkeypatch):
    """**fail closed。**

    反过来的话，一个能让这条出网请求失败的人就绕过了整道验证——
    而「让一条出网请求失败」比「伪造一个验证通过」容易得多。
    """
    async def broken(payload):
        return None

    monkeypatch.setattr(turnstile, "_post", broken)
    assert await configured.verify("tok") is False


async def test_别人的站上验过的不认(configured, monkeypatch):
    """hostname 是「这次验证在哪个站上做的」。

    不是我们的域名，说明有人把我们的 site key 嵌到了他自己的页面上，
    拿我们的密钥替他刷验证。
    """
    async def elsewhere(payload):
        return {"success": True, "hostname": "not-us.example.net"}

    monkeypatch.setattr(turnstile, "_post", elsewhere)
    assert await configured.verify("tok") is False


async def test_没报hostname时不因此拒绝(configured, monkeypatch):
    """缺字段和字段不对是两件事：前者可能是版本差异，后者是证据。"""
    async def quiet(payload):
        return {"success": True}

    monkeypatch.setattr(turnstile, "_post", quiet)
    assert await configured.verify("tok") is True


def test_页面上的站点密钥和私钥是两个东西(configured):
    """站点密钥是公开的（写进页面），私钥只在服务端。"""
    assert configured.enabled()
    assert configured.settings.turnstile_site != configured.settings.turnstile_secret
