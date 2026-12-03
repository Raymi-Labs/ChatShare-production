"""完整缓冲响应的重新压缩：边界、排除项与端到端接线。

单元部分直接打 `mirror.compress`，因为阈值/编码/排除规则都在那里；端到端
部分走真实 socket，证明 `_forward` 的缓冲分支确实把头和字节换掉了，而流式
分支一根手指都没碰。
"""
from __future__ import annotations

import gzip
import json

import pytest

from mirror import compress


# 一条足够大的 JSON：重复结构让 gzip 有稳定的压缩收益。
def _big_json() -> bytes:
    return json.dumps(
        {"items": [{"id": f"c{index}", "title": "历史会话" * 20,
                    "mapping": {"a": {"message": {"parts": ["收到" * 50]}}}}
                   for index in range(40)]},
        ensure_ascii=False,
    ).encode("utf-8")


def _json_headers() -> dict[str, str]:
    return {"content-type": "application/json; charset=utf-8"}


# ---------------------------------------------------------------- 单元测试


def test_large_json_is_gzipped_and_round_trips():
    body = _big_json()
    assert len(body) >= compress.MIN_BYTES

    wire, headers = compress.maybe_compress(_json_headers(), body, "gzip")

    assert headers["content-encoding"] == "gzip"
    assert int(headers["content-length"]) == len(wire)
    assert len(wire) < len(body) // 2, "压缩收益应该显著"
    assert gzip.decompress(wire) == body, "必须逐字节可还原"
    assert "accept-encoding" in headers["vary"].lower(), "共享缓存必须按编码分叉"


def test_callers_headers_are_not_mutated():
    """压缩后的头是新的字典；调用方还要拿原头去存明文缓存。"""
    original = _json_headers()
    compress.maybe_compress(original, _big_json(), "gzip")
    assert original == {"content-type": "application/json; charset=utf-8"}


def test_client_without_accept_encoding_stays_plain():
    body = _big_json()
    for accept in ("", "identity"):
        wire, headers = compress.maybe_compress(_json_headers(), body, accept)
        assert wire == body
        assert "content-encoding" not in {k.lower() for k in headers}
        assert "vary" not in {k.lower() for k in headers}


def test_gzip_q_zero_is_a_refusal():
    """`q=0` 是明确的拒绝，不能因为出现了 gzip 字样就压。"""
    wire, headers = compress.maybe_compress(_json_headers(), _big_json(), "gzip;q=0")
    assert wire == _big_json()
    assert "content-encoding" not in headers


def test_sse_is_never_compressed():
    body = b"data: " + b'{"token":"x"}' * 2000 + b"\n\n"
    headers = {"content-type": "text/event-stream"}
    wire, out = compress.maybe_compress(headers, body, "gzip, br")
    assert wire == body
    assert "content-encoding" not in out
    assert not compress.wants(headers, body, "gzip, br")


def test_small_response_is_not_compressed():
    body = b'{"a":1}'
    wire, headers = compress.maybe_compress(_json_headers(), body, "gzip")
    assert wire == body
    assert "content-encoding" not in headers


@pytest.mark.parametrize("content_type", [
    "image/png",
    "image/svg+xml",          # 图片类统一排除，即使本质是文本
    "font/woff2",
    "application/font-woff",
    "application/zip",
    "application/gzip",
    "application/octet-stream",
    "application/pdf",
])
def test_binary_and_precompressed_types_are_not_compressed(content_type):
    body = _big_json()
    wire, headers = compress.maybe_compress({"content-type": content_type}, body, "gzip")
    assert wire == body
    assert "content-encoding" not in headers


def test_existing_content_encoding_is_not_recompressed():
    body = _big_json()
    headers = {"content-type": "application/json", "Content-Encoding": "br"}
    wire, out = compress.maybe_compress(headers, body, "gzip")
    assert wire == body
    assert out["Content-Encoding"] == "br", "原有编码头必须原样保留"
    assert "content-length" not in out


def test_vary_is_merged_not_overwritten():
    headers = {"content-type": "application/json", "Vary": "Cookie, Origin"}
    _, out = compress.maybe_compress(headers, _big_json(), "gzip")
    values = [item.strip().lower() for item in out["Vary"].split(",")]
    assert values == ["cookie", "origin", "accept-encoding"], "保留原 Vary 并追加"


def test_content_length_is_replaced_case_insensitively():
    headers = {"Content-Type": "application/json", "Content-Length": "999999"}
    wire, out = compress.maybe_compress(headers, _big_json(), "gzip")
    lengths = [key for key in out if key.lower() == "content-length"]
    assert lengths == ["content-length"], "不能同时留下两个同义头"
    assert out["content-length"] == str(len(wire))


@pytest.mark.skipif(compress._brotli is None, reason="brotli 未安装")
def test_brotli_when_available():
    body = _big_json()
    wire, headers = compress.maybe_compress(_json_headers(), body, "gzip, br")
    # q 相同时优先 br。
    assert headers["content-encoding"] == "br"
    assert compress.decompress(wire, "br") == body
    assert len(wire) < len(body)


def test_preferred_encoding_respects_quality():
    assert compress.preferred_encoding("gzip") == "gzip"
    assert compress.preferred_encoding("identity") is None
    # br 只有在库存在时才可能被选中；否则退回 gzip。
    choice = compress.preferred_encoding("gzip;q=0.4, br;q=0.9")
    assert choice == ("br" if compress._brotli is not None else "gzip")


# ---------------------------------------------------------------- 端到端


def _serve_json(upstream, body: bytes, content_type: str = "application/json"):
    """替换 fake upstream 的一个响应，保留其余路由。"""
    original = upstream._respond

    async def respond(writer, path):
        if path.split("?", 1)[0] == "/backend-api/me":
            await upstream._send(writer, "200 OK", {"content-type": content_type}, body)
        else:
            await original(writer, path)

    return respond


async def test_proxy_gzips_large_buffered_json(proxy, monkeypatch):
    client, base, _, upstream = proxy
    body = _big_json()
    monkeypatch.setattr(upstream, "_respond", _serve_json(upstream, body))

    response = await client.get(f"{base}/backend-api/me",
                                headers={"Accept-Encoding": "gzip"})

    assert response.status_code == 200
    assert response.headers.get("content-encoding") == "gzip"
    assert int(response.headers["content-length"]) < len(body)
    assert "accept-encoding" in response.headers.get("vary", "").lower()
    # curl_cffi 收到 gzip 会自动解压；这里比对的是还原后的原文。
    assert response.content == body


async def test_proxy_never_compresses_partial_content(proxy, monkeypatch):
    """206 的 `Content-Range` 说的是明文区间；换编码会让语义错位。"""
    client, base, _, upstream = proxy
    body = _big_json()
    original = upstream._respond

    async def respond(writer, path):
        if path.split("?", 1)[0] == "/backend-api/me":
            await upstream._send(
                writer, "206 Partial Content",
                {"content-type": "application/json",
                 "content-range": f"bytes 0-{len(body) - 1}/{len(body)}"},
                body)
        else:
            await original(writer, path)

    monkeypatch.setattr(upstream, "_respond", respond)
    response = await client.get(f"{base}/backend-api/me",
                                headers={"Accept-Encoding": "gzip"})

    assert response.status_code == 206
    assert "content-encoding" not in response.headers
    assert response.content == body


async def test_proxy_keeps_plaintext_without_accept_encoding(proxy, monkeypatch):
    client, base, _, upstream = proxy
    body = _big_json()
    monkeypatch.setattr(upstream, "_respond", _serve_json(upstream, body))

    response = await client.get(f"{base}/backend-api/me",
                                headers={"Accept-Encoding": "identity"})

    assert response.status_code == 200
    assert "content-encoding" not in response.headers
    assert response.content == body


async def test_proxy_never_compresses_sse(proxy):
    """流式分支是硬约束：即使客户端接受 gzip，SSE 也必须保持原样。"""
    client, base, _, _ = proxy
    response = await client.post(
        f"{base}/backend-api/f/conversation",
        json={"message": "hi"},
        headers={"Accept-Encoding": "gzip"},
        stream=True,
    )
    try:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert "content-encoding" not in response.headers
        body = b""
        async for chunk in response.aiter_content():
            body += chunk
        assert b"[DONE]" in body
    finally:
        await response.aclose()
