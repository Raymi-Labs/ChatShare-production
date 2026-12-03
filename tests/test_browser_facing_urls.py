"""回给浏览器的地址，协议必须按浏览器实际用的那一个来。

2026-09-14 实测两例，同一根因、同一个死法 —— 都是**静默**的：

  * websocket 地址：页面是 ``https``，我们宣告 ``ws://``。浏览器按混合内容在
    ``new WebSocket(...)`` 里**同步拒绝**，调用方看到一个既不打开、也不报错的
    socket，只表现为「深度研究的进度永远不刷新」；
  * 上传地址：``request.url`` 的 scheme 来自 ASGI scope，而生产上 TLS 在 nginx
    终结，uvicorn 看到的是 http —— 于是回一个 ``http://`` 的上传地址给 https 页面，
    浏览器拦掉 PUT（CDP 实证 ``blockedReason=mixed-content``），而界面上留的是
    「请检查网络设置」，把锅甩给了用户的网络。

两处现在都走 :func:`utils.client_ip.request_scheme`：``X-Forwarded-Proto`` 优先
（本仓部署里 nginx 是覆写而非追加，客户端伪造不了），回落到请求自己的 scheme。

这一组钉的是**回给调用者自己用的地址**。邮件里那条链接走
``utils.mailer.request_origin`` 的更严规则（只在 TCP 对端是可信反代时才采信转发头），
因为那条是**给别人点开**的，答错等于把一次性 token 送到攻击者域名 —— 两个问题不同，
所以有两个函数，不是一个。
"""

import asyncio
import json

import pytest
from fastapi import Request
from fastapi.responses import Response

from gateway import backend
from utils.client_ip import browser_origin, request_scheme


def _request(host="chatshare.tv", scheme="http", forwarded=None, path="/backend-api/files",
             extra_headers=()):
    headers = [(b"host", host.encode())]
    if forwarded is not None:
        headers.append((b"x-forwarded-proto", forwarded.encode()))
    headers.extend(extra_headers)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request({
        "type": "http", "http_version": "1.1", "method": "POST", "scheme": scheme,
        "path": path, "raw_path": path.encode(), "query_string": b"",
        "headers": headers, "client": ("127.0.0.1", 51234),
        "server": ("chatshare.tv", 443), "root_path": "",
    }, receive)


# ---------------------------------------------------------------------------
# 协议本身
# ---------------------------------------------------------------------------

def test_the_forwarded_scheme_wins_over_the_asgi_scheme():
    """生产上 uvicorn 看到的永远是 http；采信它就会对 https 页面发 http 地址。"""
    assert request_scheme(_request(scheme="http", forwarded="https")) == "https"


def test_a_forwarded_scheme_list_takes_its_first_entry():
    """反代链可能给出 ``https, http``；第一个才是客户端实际用的那个。"""
    assert request_scheme(_request(scheme="http", forwarded="https, http")) == "https"


def test_without_the_header_the_request_scheme_stands():
    """直连场景（本地、内网）没有反代，请求自己的 scheme 就是对的。"""
    assert request_scheme(_request(scheme="http")) == "http"


def test_a_garbage_forwarded_scheme_falls_back_rather_than_leaking_into_the_url():
    """头是我们**拼进 URL** 的东西，所以白名单取，不是照抄。"""
    assert request_scheme(_request(scheme="https", forwarded="javascript")) == "https"


def test_browser_origin_pairs_the_browser_scheme_with_the_host_it_sent():
    assert browser_origin(_request(host="chatshare.tv", forwarded="https")) == "https://chatshare.tv"


def test_browser_origin_is_empty_when_there_is_no_host():
    assert browser_origin(_request(host="", forwarded="https")) == ""


# ---------------------------------------------------------------------------
# 上传地址：那个把 PUT 拦掉的 http://
# ---------------------------------------------------------------------------

@pytest.fixture
def upload_response(monkeypatch):
    """把上游、取号与句柄注册都换掉，只留下这一条要测的拼接。"""
    upstream = {"upload_url": "https://sdmntprwestus.oaiusercontent.com/files/abc/raw?sig=x"}

    async def _fake_proxy(request, path):
        return Response(content=json.dumps(upstream), media_type="application/json", status_code=200)

    async def _fake_token(seed):
        return "acct-token"

    monkeypatch.setattr(backend, "chatgpt_reverse_proxy", _fake_proxy)
    monkeypatch.setattr(backend, "resolve_seed_token", lambda request: "seed-x")
    monkeypatch.setattr(backend, "get_real_req_token", _fake_token)
    monkeypatch.setattr(backend.resource_proxy, "register_upload_url",
                        lambda url, seed, token: "handle123")
    return upstream


def _upload_url_from(response) -> str:
    return json.loads(response.body)["upload_url"]


def test_the_upload_target_handed_to_the_browser_is_https(upload_response):
    """实测故障本身：页面 https、我们回 http://，浏览器按混合内容静默拦掉 PUT。"""
    response = asyncio.run(backend.create_file_upload(
        _request(scheme="http", forwarded="https")))

    assert response.status_code == 200
    assert _upload_url_from(response) == "https://chatshare.tv/backend-api/resource/upload/handle123"


def test_the_upstream_signed_url_never_reaches_the_browser(upload_response):
    """顺带钉住这条路由存在的理由：带写权限的 SAS 目标不能交给用户机器。"""
    response = asyncio.run(backend.create_file_upload(
        _request(scheme="http", forwarded="https")))

    assert "oaiusercontent" not in _upload_url_from(response)
    assert "sig=" not in _upload_url_from(response)


def test_direct_api_callers_keep_the_upstream_target(monkeypatch):
    """直传 token 的调用方不在镜像源上，改动它会破坏既有 API 契约。"""
    async def _fake_proxy(request, path):
        return Response(content=json.dumps({"upload_url": "https://sdmntprwestus.oaiusercontent.com/x"}),
                        media_type="application/json", status_code=200)

    monkeypatch.setattr(backend, "chatgpt_reverse_proxy", _fake_proxy)
    request = _request(scheme="http", forwarded="https",
                       extra_headers=((b"authorization", b"Bearer " + b"x" * 45),))

    response = asyncio.run(backend.create_file_upload(request))

    assert "sdmntprwestus" in _upload_url_from(response)
