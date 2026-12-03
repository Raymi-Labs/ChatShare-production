"""connector 主机沙箱资源的 last-known-good 副本。

2026-09-14 实测：一方生态 widget（深度研究）的沙箱文档，运行时取自上游
``web-sandbox.oaiusercontent.com``。当天 09:44:03–09:44:08 UTC 上游重新部署了该沙箱：
引导页（287 字节，``last-modified`` 09:44:08）与 ``main-foMHhJws.css`` 都更新到了最新，
**同目录的 ``main-BrxRrRro1.js`` 却没传上去** —— 20/20 次 cache-busted 新鲜请求全部
``404 BlobNotFound``（Azure XML），只有零星节点还留着旧 blob。

引导页里那句 ``<script type="module" crossorigin src="/assets/main-BrxRrRro1.js">``
于是加载失败：模块不执行 → 沙箱不渲染 → 从不 postMessage 握手 → 父页面永远等不到
resize，iframe 停在 descriptor 的 ``height_hint``（实测 24px）。全程无异常、无报错，
我们这一侧一条日志都没有 —— 定位它花了几个小时，这才是真正的问题。

于是：**一方组件不该在运行时依赖一个我们控制不了的第三方源。** 上游第一次成功下发的
字节留在磁盘上，上游再抽风时回放它。这样上游坏一分钟不再等于我们白屏一分钟。

存的是**上游原始字节**，不是我们下发的字节。三条理由，按重要性排：

1. **只有存原始字节，预热才可能在「还没有任何请求」时跑起来**（见 gateway/sandbox_warm.py）。
   下发字节依赖站点域名 —— 那个域名不存在于任何配置里（生产 `SITE_BASE_URL` 为空），
   它只在真实请求的 Host 里出现。把域名烧进字节，就等于要求「先有一次成功请求」，
   而那正是我们想避免的前提：今天这次事故之所以无从回放，就是因为留档是空的，
   而它是空的，正因为容器重启之后还没人成功加载过 widget。
2. **同一个上游 body 服务两条路由**。`/sandbox/` 与 connector 主机取的是同一份上游字节
   （路径都归一到 ``assets/x.js``），区别只在改写 —— 一条把资源引用补成
   ``/sandbox/assets/...``，另一条保持根相对。存下发字节时，这两条会算出**同一个键**
   却互相喂错的变体；存原始字节则各改写各的，冲突不存在。
3. 与 ``utils/resp_cache`` 的既有约定一致：那里也缓存「未改写、未脱敏」的上游原文，
   命中后走同一条改写管线。改写因此只有一份实现。

只存 2xx。错误响应绝不入库：今天是上游的 404，明天可能是 403/429 —— 把一个第三方的
错误当成内容长期供应给用户，比留一次空白更坏。
"""
from __future__ import annotations

import hashlib
import json
import os
import time

from utils.globals import DATA_FOLDER
from utils.Logger import logger

CACHE_ROOT = os.path.join(DATA_FOLDER, "sandbox_cache")

# 单条上限。connector 主机上线的是引导页与若干 JS/CSS bundle，实测 JS bundle 在 MB 量级；
# 超过这个尺寸的一律不存（宁可回放不了，也不让一个异常大响应把磁盘写满）。
MAX_ENTRY_BYTES = 32 * 1024 * 1024


def _stem(base_url: str, path: str) -> str:
    """条目标识：对 (上游 base, 路径) 取哈希。

    用哈希而不是把路径拼进文件名：路径来自请求，直接拼就开了目录穿越的口子；
    哈希之后文件名与路径再无字面关系，traversal 无从谈起。人可读的那份留在 meta 里。
    """
    return hashlib.sha256(f"{base_url}\n{path}".encode("utf-8")).hexdigest()[:32]


def _entry_paths(base_url: str, path: str) -> tuple[str, str]:
    stem = _stem(base_url, path)
    return (os.path.join(CACHE_ROOT, f"{stem}.body"),
            os.path.join(CACHE_ROOT, f"{stem}.meta.json"))


def load(base_url: str, path: str):
    """取回该条目的 last-known-good 上游原文，取不到返回 None。

    任何异常都吞掉并当作「没有副本」：这是故障路径上的兜底，它自己不能成为新的故障源。
    """
    body_path, meta_path = _entry_paths(base_url, path)
    try:
        with open(meta_path, "r", encoding="utf-8") as fh:
            meta = json.load(fh)
        with open(body_path, "rb") as fh:
            raw = fh.read()
    except Exception:
        return None
    if not raw:
        return None
    if meta.get("as_text"):
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    else:
        content = raw
    return {
        "content": content,
        "content_type": meta.get("content_type") or "application/octet-stream",
        "stored_at": meta.get("stored_at") or 0.0,
    }


def store(base_url: str, path: str, content, content_type: str) -> bool:
    """把一份**上游原文**留在磁盘上。返回是否真的写下去了。

    字节没变就不重写（同名文件每次请求都重写会把磁盘折腾坏，而 connector 主机上
    每个用户的每次 iframe 启动都会走这里）。判据是新旧字节的 sha256 —— 不比长度：
    长度相同而内容不同正是最该被换掉的那一种。

    写盘走「临时文件 + os.replace」，避免进程在写一半时被打断留下一份半截副本 ——
    半截的 JS bundle 会让沙箱以语法错误告终，那比 404 更难查。
    """
    if not path and not content:
        return False
    as_text = isinstance(content, str)
    raw = content.encode("utf-8") if as_text else bytes(content or b"")
    if not raw or len(raw) > MAX_ENTRY_BYTES:
        # 留档没写成与「字节没变」在下发侧是同一格（x-sandbox-cache: unchanged），
        # 但两者的后果完全相反：前者意味着上游再抽风时**没有副本可回放**，
        # 下次白屏时这一行是唯一能说明留档为什么是空的证据。
        logger.warning(f"[sandbox_cache] phase=store_refused base={base_url} path={path!r} "
                       f"reason={'empty' if not raw else 'oversized'} bytes={len(raw)} "
                       f"limit={MAX_ENTRY_BYTES}")
        return False
    digest = hashlib.sha256(raw).hexdigest()
    body_path, meta_path = _entry_paths(base_url, path)
    try:
        with open(meta_path, "r", encoding="utf-8") as fh:
            if json.load(fh).get("sha256") == digest:
                return False
    except Exception:
        pass
    meta = {
        "base_url": base_url,
        "path": path,
        "content_type": content_type or "",
        "as_text": as_text,
        "bytes": len(raw),
        "sha256": digest,
        "stored_at": time.time(),
    }
    try:
        os.makedirs(CACHE_ROOT, exist_ok=True)
        tmp_body = f"{body_path}.{os.getpid()}.tmp"
        with open(tmp_body, "wb") as fh:
            fh.write(raw)
        os.replace(tmp_body, body_path)
        tmp_meta = f"{meta_path}.{os.getpid()}.tmp"
        with open(tmp_meta, "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False)
        os.replace(tmp_meta, meta_path)
    except Exception as e:
        # 磁盘写不进去是**静默**的：调用方只看到 store 返回 False，于是照常下发字节，
        # 一直到上游下次坏掉、回放落空为止。「回放不了」的成因在这里，不在那一刻。
        logger.warning(f"[sandbox_cache] phase=store_failed base={base_url} path={path!r} "
                       f"kind={type(e).__name__} bytes={len(raw)}")
        return False
    return True


def stored_paths(base_url: str) -> list[str]:
    """该上游 base 下已留档的路径（人可读），给预热与排查用。"""
    found = []
    try:
        names = os.listdir(CACHE_ROOT)
    except Exception:
        return found
    for name in names:
        if not name.endswith(".meta.json"):
            continue
        try:
            with open(os.path.join(CACHE_ROOT, name), "r", encoding="utf-8") as fh:
                meta = json.load(fh)
        except Exception:
            continue
        if meta.get("base_url") == base_url:
            found.append(meta.get("path") or "")
    return sorted(found)
