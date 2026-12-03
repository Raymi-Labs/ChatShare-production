"""深度研究的沙箱代理（方案 3.6）：widget 的运行时和它的静态资源。

**深度研究是一个官方 ecosystem widget（沙箱 iframe 小应用），不在主页面的 DOM 里。**
描述符由 `GET /backend-api/ecosystem/widget` 下发（通用转发口已放行 `backend-api/ecosystem/`），
里面的 `html` 是一份完整的组件文档；组件运行时与静态资源来自上游的通用生态沙箱
`web-sandbox.oaiusercontent.com`。**没有这一层代理，研究面板会一直白屏。**

两件必须做的事，都是实测换来的：

1. **下发时改写，不留档下发的字节。** 官方 bundle 里写死 `https://chatgpt.com` 作
   `postMessage` 的 targetOrigin。父页面在我们自己的聊天域上，targetOrigin 对不上时
   浏览器**静默丢弃**这条消息：引导页加载正常，内容区却永远停在描述符的 `height_hint`
   （实测 24px），我们这一侧一条日志都没有。所以 targetOrigin 必须改写成父页面的
   origin；沙箱自报的 `/assets/*` 也要带上我们的 `/sandbox` 前缀，否则浏览器去站点根
   找资源，404 → 模块不执行 → 同样不渲染。
2. **只留上游原始字节，下发的字节每次现改。** 上游 2026-09-14 重新部署沙箱时漏传了
   `main-*.js`（20/20 次 cache-busted 请求全 404），模块加载失败 → 不渲染 → 白屏，
   全程无异常无日志。留档是**上游原文**，不是我们下发的字节：改写结果依赖站点域名，
   存下来的话，同一个上游 body 在不同入口会互相喂错变体；存原文则各改写各的，
   预热也能在「还没有任何成功请求」的时候就跑起来。

**只留 2xx。** 上游的错误响应（404/429/403）绝不入库——把一个第三方的错误当内容
长期供应给用户，比留一次空白更坏。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from chatshare import clock
from chatshare.errors import ChatShareError
from chatshare.upstream import client
from chatshare.upstream.client import UpstreamNetworkError
from chatshare.upstream.gate import Gate

# 真正干活的通用生态沙箱。官方描述符里的 `connector_openai_deep_research` 主机不过是
# 它的一个反代入口，字节逐字节相同（实测）。
SANDBOX_HOST = "web-sandbox.oaiusercontent.com"
# 我们把它挂在这个前缀下。
SANDBOX_PREFIX = "/sandbox"
# 上游重新部署沙箱之后，我们最多多久跟着换一份。
REFRESH_AFTER = 6 * clock.HOUR
# 单条上限。超过的一律不存：宁可回放不了，也不让一个异常大的响应把磁盘写满。
MAX_ENTRY_BYTES = 32 * 1024 * 1024


class SandboxUnavailable(ChatShareError):
    """既没有留档，上游也取不到。研究面板这一次用不了。"""


@dataclass(frozen=True)
class Entry:
    """一份留档的上游原文。"""

    body: bytes
    content_type: str
    stored_at: int
    digest: str


@dataclass(frozen=True)
class Asset:
    """一份可以直接下发给浏览器的沙箱资源。"""

    body: bytes
    content_type: str
    etag: str


# ---------------------------------------------------------------------------
# 改写
# ---------------------------------------------------------------------------

_UPSTREAM_ORIGIN = b"https://chatgpt.com"
_SANDBOX_ORIGIN = b"https://" + SANDBOX_HOST.encode()
# 资源引用：`src="/assets/…"`、`href='/assets/…'`、`url(/assets/…)`。
# 带前引号或括号，避免误伤 `https://web-sandbox.oaiusercontent.com/assets/…` 这种
# 已经带主机的写法（它由上面那条整体替换处理）。
_ASSET_REF = re.compile(rb"""(?<=["'(])/assets""")


def rewrite(body: bytes, *, origin: str, prefix: str = SANDBOX_PREFIX) -> bytes:
    """把上游原文改成可以在我们站点上跑的版本。

    `origin` 是**聊天页的 origin**（父页面），不是沙箱自己的地址——targetOrigin 必须
    等于父页面的 origin，否则消息被丢弃。
    """
    target = origin.rstrip("/").encode()
    prefix_bytes = prefix.encode()
    out = body.replace(_UPSTREAM_ORIGIN, target)
    out = out.replace(_SANDBOX_ORIGIN, target + prefix_bytes)
    # 带主机的资源引用（改完之后是以站点 origin 开头的那种）跟着补前缀
    out = out.replace(target + b"/assets", target + prefix_bytes + b"/assets")
    return _ASSET_REF.sub(lambda _: prefix_bytes + b"/assets", out)


def etag(body: bytes) -> str:
    """本站自己的 ETag。上游的缓存头不可信（Cloudflare 会把长缓存钉在浏览器里），
    缓存策略由我们定，所以指纹也要我们自己算。"""
    return '"' + hashlib.sha256(body).hexdigest()[:32] + '"'


# ---------------------------------------------------------------------------
# 留档
# ---------------------------------------------------------------------------

class Archive:
    """上游原文的 last-known-good 副本，落在磁盘上。

    条目身份是 (上游主机, 路径) 的哈希：**路径来自请求，直接拼进文件名就开了目录
    穿越的口子**，哈希之后文件名与路径再无字面关系。查询串不参与身份——沙箱的引导页
    与资源对所有用户是同一份字节，按查询串分档会让每次启动各存一份。
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _paths(self, host: str, path: str) -> tuple[Path, Path]:
        stem = hashlib.sha256(f"{host}\n{path}".encode()).hexdigest()[:32]
        return self.root / f"{stem}.body", self.root / f"{stem}.meta.json"

    def load(self, host: str, path: str) -> Entry | None:
        body_path, meta_path = self._paths(host, path)
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            body = body_path.read_bytes()
        except (OSError, ValueError):
            return None
        if not body:
            return None
        return Entry(body, str(meta.get("content_type") or "application/octet-stream"),
                     int(meta.get("stored_at") or 0), str(meta.get("digest") or ""))

    def store(self, host: str, path: str, body: bytes, content_type: str) -> bool:
        """留一份上游原文。返回是否真的写下去了。

        字节没变就不重写：沙箱资源在 MB 量级，每次请求都重写会把磁盘折腾坏。
        判据是新旧字节的 sha256，不比长度——长度相同而内容不同正是最该换掉的那一种。
        写盘走「临时文件 + os.replace」：半截的 JS bundle 会让沙箱以语法错误告终，
        那比 404 更难查。
        """
        if not body or len(body) > MAX_ENTRY_BYTES:
            return False
        digest = hashlib.sha256(body).hexdigest()
        body_path, meta_path = self._paths(host, path)
        existing = self.load(host, path)
        if existing is not None and existing.digest == digest:
            return False

        self.root.mkdir(parents=True, exist_ok=True)
        meta = {"host": host, "path": path, "content_type": content_type,
                "bytes": len(body), "digest": digest, "stored_at": clock.now()}
        for target, payload in ((body_path, body),
                                (meta_path, json.dumps(meta).encode("utf-8"))):
            tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
            tmp.write_bytes(payload)
            os.replace(tmp, target)
        return True


# ---------------------------------------------------------------------------
# 取回与下发
# ---------------------------------------------------------------------------

async def refresh(gate: Gate, archive: Archive, *, account_id: str, path: str,
                  query: str = "", headers: dict[str, str] | None = None) -> Entry:
    """从上游取一份原文并留档。这是**预热**的入口（每 6 小时跑一次）。

    取的是沙箱主机上的资源，走这个号固定的出口与指纹——和其他出网请求一样经过闸口。
    """
    url = f"https://{SANDBOX_HOST}/{path.lstrip('/')}"
    if query:
        url = f"{url}?{query}"

    lease = await gate.acquire(account_id, "file")
    try:
        response = await client.request(lease, "GET", url, headers=headers)
    except UpstreamNetworkError as exc:
        await lease.release(client.network_outcome(exc))
        raise
    body = response.body or b""
    await lease.release(response.outcome(body))

    if response.status != 200 or not body:
        # 错误响应绝不入库：上游今天漏传一个文件，我们不能把它当内容长期供应。
        raise SandboxUnavailable(f"沙箱资源取不到: {path} -> {response.status}")

    content_type = response.headers.get("content-type", "application/octet-stream")
    archive.store(SANDBOX_HOST, path, body, content_type)
    return Entry(body, content_type, clock.now(), hashlib.sha256(body).hexdigest())


async def serve(gate: Gate, archive: Archive, *, account_id: str, path: str, origin: str,
                query: str = "", headers: dict[str, str] | None = None) -> Asset:
    """取一份可以下发给浏览器的沙箱资源。

    有留档就用留档，过期了才去上游换一份；**上游这一次坏了不等于用户白屏**——
    留着上一次成功的原文顶上，这正是 2026-09-14 那次事故要买的保险。
    """
    entry = archive.load(SANDBOX_HOST, path)
    if entry is None or clock.now() - entry.stored_at > REFRESH_AFTER:
        try:
            entry = await refresh(gate, archive, account_id=account_id, path=path,
                                  query=query, headers=headers)
        except (SandboxUnavailable, UpstreamNetworkError):
            if entry is None:
                raise
            # 回放上一次成功的原文。留档为空的情况由上面那行抛出，交给上层报错。
    return Asset(rewrite(entry.body, origin=origin), entry.content_type, etag(entry.body))
