"""把**已经解压**的完整响应重新压缩后再交给浏览器。

背景：上游的 gzip/br 由 curl 在取回时自动解开（`upstream.Gate` 依赖这个行为），
而 `RESPONSE_DROP` 又把 `content-encoding` / `content-length` 丢掉，于是镜像
一直按明文下发。对历史会话这种大 JSON 是灾难：实测一条 1.24 MB 的会话上游
压缩后约 206 KB，经过镜像变成 1.24 MB 明文，打开一次还要取两三个接口，传输
放大 6 倍。

这里只处理**已经完整缓冲**的 body。流式响应（SSE、WebSocket、边收边发）
绝对不能碰：压缩需要等到整个 body 结束，会破坏实时性，而且客户端可能已经在
按流解析。调用方只应在走 `Response(raw, ...)` 的缓冲分支里调用本模块；本模块
自己也会拒绝 `text/event-stream`，作为第二道保险。

阈值与排除项的理由：
* 小于 1 KB 不压缩。gzip 头本身约 20 字节，加上 CPU 与 `Vary` 带来的缓存
  分叉，在这个尺寸上通常不划算，而且很多轮询响应本来就只有几百字节。
* 只压缩文本类 MIME（JSON / JS / HTML / CSS / 纯文本等）。图片、字体、
  zip、pdf、wasm、以及已经压缩过的格式（gzip/br/zstd）再压一次不会变小，
  只会白烧 CPU；这里用**白名单**而不是黑名单，未知二进制默认不碰。
* 客户端没发 `Accept-Encoding` 就保持明文，不猜。
* 响应头里已经有 `content-encoding`（例如别的层已经编码过）就不重复处理。
* 压缩结果不比原文小的时候回退明文，避免「越压越大」。
"""
from __future__ import annotations

import gzip

try:  # brotli 是可选依赖；没装就只支持 gzip。
    import brotli as _brotli
except ImportError:  # pragma: no cover - 取决于部署环境
    _brotli = None


# 小于这个字节数不压缩。见模块文档中的理由。
MIN_BYTES = 1024

# gzip 级别 6：默认的性价比档位。历史会话是 1 MB 量级，9 级只会多花 CPU，
# 体积差别很小。
GZIP_LEVEL = 6

# brotli 的质量档位同样取中间值，避免在大 body 上拖慢事件循环所在的线程池。
BROTLI_QUALITY = 5

# 明确支持的编码，按体积/兼容性排序用于 q 值相同时的取舍。
SUPPORTED = ("br", "gzip")

# 流式 MIME：即使调用方误传进来也绝不压缩。
_STREAMING_TYPES = {
    "text/event-stream",
    "multipart/x-mixed-replace",
}

# 明确的可压缩文本类型。`text/*` 与 `+json` / `+xml` 另行放行。
_TEXT_TYPES = {
    "application/json",
    "application/javascript",
    "application/x-javascript",
    "application/ecmascript",
    "application/xml",
    "application/xhtml+xml",
    "application/rss+xml",
    "application/atom+xml",
    "application/manifest+json",
}


def _header_key(headers: dict[str, str], name: str) -> str | None:
    """返回大小写不敏感匹配到的实际键名。"""
    lowered = name.lower()
    for key in headers:
        if key.lower() == lowered:
            return key
    return None


def _header_value(headers: dict[str, str], name: str) -> str:
    key = _header_key(headers, name)
    return headers[key] if key is not None else ""


def _set_header(headers: dict[str, str], name: str, value: str) -> None:
    """设置头并清掉大小写不同的同名旧键，避免同时出现两个。"""
    key = _header_key(headers, name)
    if key is not None and key != name:
        headers.pop(key, None)
    headers[name] = value


def _content_type(mime: str) -> str:
    """去掉 `; charset=…` 之类的参数并转小写。"""
    return mime.split(";", 1)[0].strip().lower()


def compressible(mime: str) -> bool:
    """这个 MIME 是否值得压缩（白名单）。"""
    mime = _content_type(mime)
    if not mime:
        return False
    if mime in _STREAMING_TYPES:
        return False
    if mime.startswith("text/"):
        return True
    if mime in _TEXT_TYPES:
        return True
    # `application/vnd.api+json`、`image/svg+xml` 之外的 +json/+xml。
    # SVG 虽然本质是文本，但按任务要求「图片不压」统一排除。
    if mime.startswith("image/"):
        return False
    return mime.endswith("+json") or mime.endswith("+xml")


def _accepted(header: str) -> dict[str, float]:
    """解析 `Accept-Encoding`：`gzip;q=0.8, br;q=1, *;q=0`。"""
    result: dict[str, float] = {}
    for part in (header or "").split(","):
        token, _, params = part.strip().partition(";")
        token = token.strip().lower()
        if not token:
            continue
        quality = 1.0
        for param in params.split(";"):
            name, _, value = param.strip().partition("=")
            if name.strip().lower() == "q":
                try:
                    quality = float(value)
                except ValueError:
                    quality = 0.0
        result[token] = quality
    return result


def _quality(accepted: dict[str, float], name: str) -> float:
    if name in accepted:
        return accepted[name]
    return accepted.get("*", 0.0)


def available(name: str) -> bool:
    return name == "gzip" or (name == "br" and _brotli is not None)


def preferred_encoding(accept_encoding: str) -> str | None:
    """挑一个既被客户端接受、本机又能编码的算法；没有就 None。

    按 q 值选最高；q 相同时优先 br（通常更小），再 gzip。`q=0` 视为拒绝。
    """
    if not accept_encoding:
        return None
    accepted = _accepted(accept_encoding)
    choices = [name for name in SUPPORTED if available(name) and _quality(accepted, name) > 0]
    if not choices:
        return None
    return max(choices, key=lambda name: (_quality(accepted, name), -SUPPORTED.index(name)))


def _encode(name: str, body: bytes) -> bytes | None:
    if name == "gzip":
        # mtime=0 让同样的输入得到同样的字节，便于测试与缓存比对。
        return gzip.compress(body, compresslevel=GZIP_LEVEL, mtime=0)
    if name == "br" and _brotli is not None:
        return _brotli.compress(body, quality=BROTLI_QUALITY)
    return None


def _append_vary(headers: dict[str, str]) -> None:
    """把 `Accept-Encoding` 并入 Vary，保留已有的 Vary 值。"""
    key = _header_key(headers, "vary")
    if key is None:
        headers["vary"] = "Accept-Encoding"
        return
    values = [item.strip().lower() for item in headers[key].split(",")]
    if "*" in values or "accept-encoding" in values:
        return
    headers[key] = f"{headers[key].rstrip()}, Accept-Encoding"


def wants(headers: dict[str, str], body: bytes, accept_encoding: str) -> bool:
    """便宜的预判：这次是否值得进入压缩流程（不真正压缩）。

    调用方用它决定要不要把压缩丢到线程池；真正的体积比较仍在
    `maybe_compress` 里做。
    """
    if not body or len(body) < MIN_BYTES:
        return False
    if not accept_encoding:
        return False
    if _header_key(headers, "content-encoding") is not None:
        return False
    if not compressible(_header_value(headers, "content-type")):
        return False
    return preferred_encoding(accept_encoding) is not None


def maybe_compress(headers: dict[str, str],
                   body: bytes,
                   accept_encoding: str) -> tuple[bytes, dict[str, str]]:
    """完整缓冲的响应：能压则压，否则原样返回。

    返回 `(body, headers)`。不修改传入的 `headers`，调用方可以继续用原始
    字典（例如把它连同明文 body 存进响应缓存）。
    """
    if not wants(headers, body, accept_encoding):
        return body, dict(headers)

    encoding = preferred_encoding(accept_encoding)
    if encoding is None:  # wants() 已经保证非 None，保守兜底
        return body, dict(headers)

    compressed = _encode(encoding, body)
    if compressed is None or len(compressed) >= len(body):
        # 不划算就退回明文，宁可不压也不放大。
        return body, dict(headers)

    out = dict(headers)
    # 旧的 length 对应的是明文；不同大小写都清掉，再写压缩后的长度。
    length_key = _header_key(out, "content-length")
    if length_key is not None:
        out.pop(length_key, None)
    _set_header(out, "content-encoding", encoding)
    _set_header(out, "content-length", str(len(compressed)))
    _append_vary(out)
    return compressed, out


def decompress(body: bytes, encoding: str) -> bytes:
    """测试与诊断用：把本模块产出的字节还原。"""
    if encoding == "gzip":
        return gzip.decompress(body)
    if encoding == "br" and _brotli is not None:
        return _brotli.decompress(body)
    raise ValueError(f"unsupported encoding: {encoding}")
