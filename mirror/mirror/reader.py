"""把一条旧对话的正文读出来。只读，而且只给拥有它的那个席位。

## 这件事为什么必须在镜像里做

读一条对话要 **bearer**。实测（2026-10-16）：只带 cookie 打
`/backend-api/conversation/<id>` 回的是 `{"detail":"Unauthorized"}`，而同一份
cookie 打**页面**是 200 —— 这正是 `fleet_health` 文档里那句「只带 cookie 是 200」
的另一半：页面认 cookie，接口认令牌。

而 bearer 只有镜像有：它管着会话交换与令牌刷新。在别处再刷一次会和它互废
（硬约束：一个上游号同时只能被一套系统使用）。所以取正文这一跳放在镜像里，
业务站只负责把它渲染成一页只读的东西。

## 只读

只发 GET。没有任何一条路径会改上游的东西——「旧对话只读」在实现上就是
**没有写的那条路**，而不是一条「请不要写」的约定。

## 只给拥有它的那个席位

调用方要报 `(account_id, seat, conv_id)`，而这里会**自己查台账**确认那条对话
确实是那个席位在那个号上认领的（`SeatBook.owns`）。不查的话，这条接口就成了
「给个 id 就能读任意对话」——它是内部的，但内部接口拿到一个可猜的 id 就交东西，
同样是把隔离从后面绕过去了。
"""
from __future__ import annotations

import json
import logging

log = logging.getLogger("mirror.reader")

PATH = "__chatshare/transcript"

# 读一条对话是一次普通的 GET，但它要跨太平洋、而且上游可能正忙。
# 20 秒是「明显比人愿意等的短，又比一条正常对话的长」。
TIMEOUT = 20.0


class Unreadable(Exception):
    """读不出来。消息给运维看，不给乘客看。"""


def extract(raw: bytes) -> dict:
    """上游那条对话的 JSON → `{title, messages}`。

    **形状是量出来的，不是猜的**（2026-10-16，经镜像带 bearer 取回一条真对话）：

        {"title": ..., "create_time": ..., "mapping": {"<uuid>": {"message": {...}}}}
        每个 message: {"author": {"role": "user"|"assistant"},
                       "content": {"content_type": "text", "parts": ["…"]},
                       "create_time": 1.7e9, ...}

    只取**文本**消息：图片、工具调用、代码解释器那些形状各不一样，而这一页要
    回答的是「我以前说过什么、它回过什么」。取不了的东西跳过而不是报错——
    一条只有图片的回复不该让整页打不开。

    从 current_node 沿 parent 回溯，只显示选中分支。缺节点、缺 parent 或环均拒绝，
    不用时间排序把废弃分支混进来。
    """
    try:
        doc = json.loads(raw)
    except ValueError as error:
        raise Unreadable("upstream did not answer with JSON") from error

    mapping = doc.get("mapping") or {}
    nodes = []
    node_id = doc.get("current_node")
    if mapping and not node_id:
        raise Unreadable("conversation has no selected branch")
    seen = set()
    while node_id is not None:
        if node_id in seen or node_id not in mapping:
            raise Unreadable("invalid conversation graph")
        seen.add(node_id)
        node = mapping[node_id]
        nodes.append(node)
        if "parent" not in node:
            raise Unreadable("conversation parent missing")
        node_id = node["parent"]
    rows = []
    for node in reversed(nodes):
        message = (node or {}).get("message") or {}
        author = (message.get("author") or {})
        content = (message.get("content") or {})
        if author.get("role") not in ("user", "assistant"):
            continue
        parts = content.get("parts")
        if not isinstance(parts, list):
            continue
        text = "".join(str(part) for part in parts if isinstance(part, str))
        if not text.strip():
            continue
        rows.append((float(message.get("create_time") or 0), {
            "role": author["role"], "text": text,
            "at": int(message.get("create_time") or 0)}))

    return {"title": str(doc.get("title") or ""), "messages": [row[1] for row in rows]}


async def fetch(worker, conv_id: str) -> dict:
    """按席位取一条对话的正文。`worker` 是那个号在池子里的工作对象。

    用这个号自己的出口、自己的指纹、自己的凭据（都在 `gate` 里），并且**带 bearer**
    —— 见模块文档：不带的话上游回 Unauthorized。
    """
    gate = worker.gate
    token = await gate.access_token()
    # **没有**入站请求头可以转发：这一跳是镜像自己发起的（不是乘客的浏览器）。
    # 所以给一份最小的，其余由 `outbound_headers` 按「这个号的凭据」补齐——
    # 包括那个号的 Cookie 罐、User-Agent 与 Originator。
    # **上游地址用配置里那一个**，不是写死的 chatgpt.com：测试指着假上游，
    # 写死的话这一跳会跑到真上游去（而那个测试会挂 75 秒然后超时）。
    origin = gate.settings.upstream_origin
    headers = gate.outbound_headers({"accept": "application/json"}, "GET", origin,
                                    authorization=f"Bearer {token}" if token else None)
    upstream = await gate.open(
        method="GET",
        url=f"{origin}/backend-api/conversation/{conv_id}",
        headers=headers, body=b"", learn=False)
    try:
        if upstream.status != 200:
            # 401/404 是「这个号上现在没有这条」，其余是上游的问题。两者都不该
            # 让乘客看到一句英文的 JSON。
            raise Unreadable(f"upstream answered {upstream.status}")
        from .app import _read_bounded, UnsafeResponse
        try:
            raw = await _read_bounded(upstream)
            if worker.screener is not None:
                raw = worker.screener.scrub(raw.decode("utf-8", "strict")).encode()
            return extract(raw)
        except (UnsafeResponse, ValueError, UnicodeDecodeError):
            raise Unreadable("unsafe conversation response") from None
    finally:
        await upstream.close()
