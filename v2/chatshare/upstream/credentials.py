"""账号凭据的读取口径——**唯一一处**。

库里存的是 v1 的**存储形态**：``sess-<真实的会话 cookie>``。旧
``chatgpt/refreshToken.py`` 把这两件事分得很清楚（「带前缀的是存储形态，剥除后的是
cookie 真实值」），v2 的库直接继承了那一列，却没有人剥。

**带着前缀发出去，上游把这一枪当成没登录**，回一个 HTTP 200 的登出正文；从外面看
就是「整个号池的会话同时失效」。2026-09-30 实测：39 个号在同一轮里全被判鉴权失败，
而把前缀剥掉之后，抽查的两个号立刻换出了 access token。一次搬家漏掉 5 个字符，
长得像一次全池事故。

**别的 kind 原样发出**：``rt_`` 是刷新令牌自身的一部分（Auth0 那一代就是
``rt_<nonce>.<payload>``），不是包装，剥掉就把令牌弄坏了。

放在 ``upstream`` 而不是 ``pool``：这是「发给上游的形态」，而且 ``gate`` 也要读，
而 ``pool`` 与 ``upstream`` 的依赖方向是单向的（``pool`` → ``upstream``）。
"""
from __future__ import annotations

import json
import sqlite3
from typing import Mapping

SESSION_KIND = "sess"
JAR_KIND = "jar"
SESSION_COOKIE = "__Secure-next-auth.session-token"
_SESSION_STORAGE_PREFIX = "sess-"

# NextAuth 把超过 4KB 的 JWE 拆成 `.0/.1/.2` 多条 cookie。分片标记 `|||` 是
# **内部约定**，不是上游协议——库里的 `sess` 凭据可能是分片的。
CHUNK_SEPARATOR = "|||"


def session_cookies(secret: str) -> dict[str, str]:
    """会话凭据 → 该发给上游的那几条 cookie。

    分片与单片的区别只有这里知道，所以出网那一层不必再判断一次。
    """
    pieces = secret.split(CHUNK_SEPARATOR)
    if len(pieces) == 1:
        return {SESSION_COOKIE: secret}
    return {f"{SESSION_COOKIE}.{index}": piece
            for index, piece in enumerate(pieces) if piece}


def cookies_of(credentials: Mapping[str, str]) -> dict[str, str]:
    """一个号的**全部**出网 cookie。

    **这是「整包」的入口。** 只发一条 `session-token` 是不够的：一个已登录的
    浏览器会话到 chatgpt.com 是**一整包状态**——会话令牌 + 设备身份（`oai-did`）
    + Cloudflare 放行票据（`cf_clearance`），而且这一包绑在设备和出口 IP 上。
    只回放其中一条，上游会在**一部分**请求上认不出这个会话，回的是一张
    Cloudflare 挑战页（`cf-mitigated: challenge`，实测 8.9KB）；前端拿到挑战页
    找不到会话，就渲染成**匿名态**——页面看着还在，发消息毫无反应。

    两处来源：
      * `sess` —— 我们存的会话令牌（唯一一条我们自己的凭据）；
      * `jar`  —— **上游自己下发的其余 cookie**，由 `pool/session_jar` 定期快照回库。
        上游在响应里 `Set-Cookie` 什么（`cf_clearance`、`oai-did`、`__cf_bm` …），
        我们就存什么、下次带什么。v1 的做法就是这个（`gateway/frontend_sync.py`
        里那句「整包返回的 jar，其中也包含设备 cookie」）。

    **顺序**：先放 `jar`，再放 `sess` 覆盖同名的——我们自己存的那条是权威，
    上游偶尔会在响应里回一个过期的同名 cookie。
    """
    cookies: dict[str, str] = {}
    raw = credentials.get(JAR_KIND)
    if raw:
        try:
            stored = json.loads(raw)
        except ValueError:
            stored = None
        if isinstance(stored, dict):
            cookies.update({str(k): str(v) for k, v in stored.items() if v})
    secret = credentials.get(SESSION_KIND)
    if secret:
        cookies.update(session_cookies(secret))
    return cookies


def unwrap(kind: str, secret: str) -> str:
    """存储形态 → 发给上游的形态。

    两种形态都接受：v1 自己也是这么写的（「外部传入时已剥除 or 保留都支持」）。
    已经剥过的再剥一次是空操作。
    """
    if kind == SESSION_KIND and secret.startswith(_SESSION_STORAGE_PREFIX):
        return secret[len(_SESSION_STORAGE_PREFIX):]
    return secret


def read_credentials(conn: sqlite3.Connection, account_id: str) -> dict[str, str]:
    """当前有效的凭据，已按上游口径剥掉存储前缀。轮换后旧版本退休，只取没退休的那一份。

    **闸口放行与池子取号都从这里读。** 同一段口径写两遍，一定有一份先漂移，
    而漂移的表现是「闸口认为凭据没问题、清理认为有问题」这种互相矛盾的故障。
    """
    rows = conn.execute(
        "SELECT kind, secret FROM account_credentials"
        " WHERE account_id=? AND retired_at IS NULL",
        (account_id,),
    ).fetchall()
    return {row["kind"]: unwrap(row["kind"], row["secret"]) for row in rows}
