"""A fake upstream: just enough HTTP to prove the transport, nothing more.

Hand-rolled on asyncio on purpose. Putting a web framework in the middle of this
test would give it the chance to buffer, coalesce or normalise exactly the things
M0 is supposed to guarantee, and the test would then be checking the framework
rather than the proxy.

It records every request it receives, so tests can assert what upstream actually
saw (cookie substitution, Host, Origin) rather than what we meant to send.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field

# The session cookie we present upstream, standing in for the harvested bundle.
# Shared by the fixture and the assertions about what upstream received.
OUR_COOKIE = "session-token-from-our-bundle"

# The page carries two kinds of official absolute URL: a script src and an href.
PAGE = (
    b'<!doctype html><html><head><title>ChatGPT</title>'
    b'<script id="client-bootstrap" type="application/json">'
    b'{"session":{"user":{"email":"owner@example.com","id":"user-real"}}}</script>'
    b"</head><body>"
    b'<script src="https://chatgpt.com/cdn/assets/app.js"></script>'
    b'<a href="https://chatgpt.com/c/abc">thread</a>'
    b'<img src="//chatgpt.com/favicon.ico">'
    b"</body></html>"
)

# The bundle hardcodes the official origin in its own logic; if this survives
# unrewritten, the browser leaves our domain.
# PNG 魔数 + 触发筛查/改写的字节：`\u` 让 needs_work_bytes 为真，
# `chatgpt.com` 让 needs_rewrite 为真。二进制必须原样出去。
ESTUARY_PNG = (b'\x89PNG\r\n\x1a\n' + b'\x00\x00\x00\rIHDR' +
               b'note \\u chatgpt.com end')

APP_JS = b'function Wue(){return location.origin===`https://chatgpt.com`}'

# Written as raw bytes rather than via json.dumps, because the realistic case is
# a URL carrying JSON's escaped-slash form (`\/\/`) on the wire. json.dumps would
# double-escape it into `\\/\\/`, which no real API sends, and the test would then
# be checking a shape that never happens.
ME = (
    b'{"id":"user-real","email":"owner@example.com","plan_type":"free",'
    b'"avatar":"https://chatgpt.com/avatar/u1.png",'
    b'"escaped":"https:\\/\\/chatgpt.com\\/c\\/def"}'
)

# The account's real access token, as the harvest holds it. What upstream hands
# back in the session exchange, and the one thing the browser must never see.
REAL_TOKEN = b"test-token"
SESSION = (b'{"accessToken":"' + REAL_TOKEN + b'","sessionToken":"sess-1",'
           b'"ip":"203.0.113.9","user":{"name":"zed","email":"owner@example.com"}}')

# The tool catalogue — what the frontend reads to decide what to offer. It carries
# `app_pairing`, which the policy does not include, so the filter has something to
# prove rather than nothing to do.
MODELS = (b'{"models":[{"slug":"auto","enabled_tools":["tools","search","app_pairing"]},'
          b'{"slug":"research","enabled_tools":["tools"]}]}')

# A path the whitelist does not include. It answers 200 with a marker, so a hole
# in the wall shows up as a passing request rather than as a missing response.
SHARE = b'{"share_id":"a-public-link-that-should-never-exist"}'

# The two responses the mirror caches. Both are real paths with real bodies, so
# the cache tests exercise a cache that was filled by a *good* answer — before
# these existed the widget test passed by caching a 404.
WIDGET = b'{"widget":"descriptor"}'
# Three conversations, so a filter that removes nothing is distinguishable from
# one that removes the wrong thing.
# `c-new` is the one a send will claim; the other three stay unclaimed and so
# belong to the owner. A filter that removes nothing, and one that removes the
# wrong thing, are then both distinguishable from a correct one.
# Two generated images. The `id` is the image's own and is claimed by nothing —
# what decides an image's seat is the conversation that produced it, which is why
# the filter keys on `conversation_id` and not on `id`.
IMAGES = (b'{"items":[{"id":"s_aaa","conversation_id":"c1"},'
          b'{"id":"s_bbb","conversation_id":"c-new"}],"cursor":null}')

# Two features with a spendable count. Three of everything, so three seats get
# one each — a remainder of zero keeps the arithmetic out of the test.
LIMITS = (b'{"limits_progress":['
          b'{"feature_name":"file_upload","remaining":3,"reset_after":"2026-12-01T00:00:00Z"},'
          b'{"feature_name":"deep_research","remaining":3,"reset_after":"2026-12-01T00:00:00Z"},'
          b'{"feature_name":"image_gen","remaining":3,"reset_after":"2026-12-01T00:00:00Z"}],'
          b'"model_limits":[],"file_attachment_limits":{"max_size_mb":512}}')

CONVERSATIONS = (b'{"items":[{"id":"c1","title":"one"},{"id":"c2","title":"two"},'
                 b'{"id":"c3","title":"three"},{"id":"c-new","title":"mine"}],'
                 b'"total":4,"limit":28,"offset":0}')

# 一条对话的正文，形状取自真机（2026-10-16）。**键的字典序与先后相反**：
# `zzz` 在前、`aaa` 在后，而时间戳说的正好反过来——按字典序排的实现会当场现形。
# 里面还夹一条**图片**消息：它是「取不了的东西跳过而不是报错」那一条的题面。
CONVERSATION_BODY = json.dumps({
    "title": "确认收到",
    "current_node": "pic",
    "create_time": 1700000000,
    "mapping": {
        "zzz": {"parent": "aaa", "message": {"id": "m2", "author": {"role": "assistant"},
                            "content": {"content_type": "text", "parts": ["收到"]},
                            "create_time": 1700000060}},
        "aaa": {"parent": None, "message": {"id": "m1", "author": {"role": "user"},
                            "content": {"content_type": "text",
                                        "parts": ["只回两个字：收到"]},
                            "create_time": 1700000000}},
        "pic": {"parent": "zzz", "message": {"id": "m3", "author": {"role": "assistant"},
                            "content": {"content_type": "multimodal_text",
                                        "parts": [{"asset_pointer": "file-service://x"}]},
                            "create_time": 1700000120}},
    },
}, ensure_ascii=False).encode("utf-8")

# The id the send stream says upstream assigned. The real one arrives exactly
# once, inside an event, which is what makes the claim a stream scan rather than
# a response rewrite.
NEW_CONVERSATION_ID = "c-new"

# The sandbox bootstrap: root-relative asset reference, and the hardcoded
# `postMessage` targetOrigin that decides whether the widget can talk to its
# parent at all.
SANDBOX_PAGE = (
    b'<!doctype html><html><head><title>sandbox</title>'
    b'<script type="module" crossorigin src="/assets/main-BfZiUNUl.js"></script>'
    b'</head><body><script>const targetOrigin="https://chatgpt.com";</script>'
    b"</body></html>"
)

STREAM_TOKENS = ("Hel", "lo ", "world")
STREAM_GAP = 0.15


@dataclass
class Seen:
    """What upstream actually received."""
    method: str
    target: str
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""


class FakeUpstream:
    def __init__(self) -> None:
        self.seen: list[Seen] = []
        self._server: asyncio.AbstractServer | None = None
        self.port: int = 0
        # path -> status, consumed by the next request for it. How a rate limit
        # is reproduced: the same URL answers 200 and then refuses.
        self._forced: dict[str, tuple[int, str]] = {}
        # Uploads really do lower the account's remaining upstream, and the
        # tests that care about the split need that to be true here too —
        # otherwise "re-read the live number" and "keep the frozen one" give the
        # same answer and the test cannot tell them apart.
        self.uploads = 0
        # path -> (content type, body), answered before anything else. How the
        # server-rendered build is reproduced: the same URL, a different body.
        self.pages: dict[str, tuple[str, bytes]] = {}
        # path -> extra response headers for a fixed page.
        self.extra_headers: dict[str, list[tuple[str, str]]] = {}
        # Whether the send's stream says a picture was generated. Off by default,
        # because it is what charges the seat's allowance — a send that quietly
        # spent somebody's image allowance would make every other quota test lie.
        self.image_gen = False
        # 上游卡住多久才吐第一个字节。规格里的「上游一直不出字」——
        # 用它把 `app._first_token_watchdog` 逼出来。
        self.stall_seconds = 0.0
        # 冷启动的样子：会话交换的第一发回一个**空的** accessToken，同时下发一份
        # 新的 cookie；带着它再来一次才换得出来。实测就是这个形状——镜像以前把
        # 这一发的 Set-Cookie 丢掉了，于是第一个请求不带令牌问上游，而上游对
        # 不带令牌的文档给的是一份降级页（输入框永远挂不起来）。
        self.cold_session = False
        self.session_calls = 0
        # Work's rolling percentage windows. `reset_at` is far enough out that
        # a test never mistakes it for an expired window unless it says so.
        self.work_usage: dict = {
            "rate_limit": {
                "primary_window": {"used_percent": 0.0, "reset_at": 4102444800},
                "secondary_window": {"used_percent": 0.0, "reset_at": 4102444800},
            }
        }
        self.work_usage_calls = 0

    def fail_next(self, path: str, status: int, reason: str = "Too Many Requests") -> None:
        self._forced[path.split("?", 1)[0]] = (status, reason)

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                head = await reader.readuntil(b"\r\n\r\n")
            except asyncio.IncompleteReadError:
                return
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    key, value = line.split(":", 1)
                    headers[key.strip().lower()] = value.strip()
            length = int(headers.get("content-length") or 0)
            body = await reader.readexactly(length) if length else b""

            path = target.split("?", 1)[0]
            self.seen.append(Seen(method, target, headers, body))
            await self._respond(writer, path)
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _send(self, writer: asyncio.StreamWriter, status: str, headers: dict[str, str],
                    body: bytes) -> None:
        out = [f"HTTP/1.1 {status}"]
        out.extend(f"{k}: {v}" for k, v in headers.items())
        out.append(f"content-length: {len(body)}")
        out.append("")
        writer.write(("\r\n".join(out) + "\r\n").encode("latin-1") + body)
        await writer.drain()

    async def _respond(self, writer: asyncio.StreamWriter, path: str) -> None:
        base = path.split("?", 1)[0]
        if path in self.pages:
            content_type, body = self.pages[path]
            headers = {"content-type": content_type}
            headers.update(self.extra_headers.get(path, []))
            await self._send(writer, "200 OK", headers, body)
            return
        forced = self._forced.pop(base, None)
        if forced is not None:
            status, reason = forced
            await self._send(writer, f"{status} {reason}",
                             {"content-type": "application/json"},
                             b'{"detail":"rate limited"}')
            return

        if path == "/":
            await self._send(writer, "200 OK", {
                "content-type": "text/html; charset=utf-8",
                # Upstream sets its cookies for its own domain; a browser on ours
                # would drop these unless the attribute is removed.
                "set-cookie": "__Secure-next-auth.session-token=fresh; "
                              "Path=/; Secure; HttpOnly",
                # The policy names the sandbox hosts the page may frame, exactly
                # as upstream does.
                "content-security-policy":
                    "default-src 'self' https://chatgpt.com "
                    "https://*.web-sandbox.oaiusercontent.com "
                    "https://web-sandbox.oaiusercontent.com",
            }, PAGE)
        elif path == "/cdn/assets/app.js":
            await self._send(writer, "200 OK",
                             {"content-type": "application/javascript"}, APP_JS)
        elif path == "/backend-api/me":
            await self._send(writer, "200 OK", {"content-type": "application/json"}, ME)
        elif path == "/cdn-cgi/trace":
            # 出口 IP。探活要能回答「这次是从哪个地址出去的」——出口漂移
            # （凭据是在 A 录的、现在从 B 出去）是封号信号里最明显的一种。
            await self._send(writer, "200 OK", {"content-type": "text/plain"},
                             b"fl=1f2\nh=chatgpt.com\nip=203.0.113.7\nts=1\n")
        elif path == "/api/auth/session":
            self.session_calls += 1
            headers = {"content-type": "application/json"}
            if self.cold_session and self.session_calls == 1:
                # 第一发换不出来，但**这一发里的 cookie 是新的**——真实的上游
                # 就是这么把旧会话换掉的，而带着新 cookie 再来一次才换得出来。
                headers["set-cookie"] = (
                    "__Secure-next-auth.session-token=fresh; Path=/; HttpOnly; Secure")
                await self._send(writer, "200 OK", headers, b'{"accessToken":null}')
            else:
                await self._send(writer, "200 OK", headers, SESSION)
        elif path == "/backend-api/models":
            await self._send(writer, "200 OK", {"content-type": "application/json"}, MODELS)
        elif path == "/backend-api/share/v2/create":
            await self._send(writer, "200 OK", {"content-type": "application/json"}, SHARE)
        elif path == "/backend-api/ecosystem/boom":
            # Upstream answering badly, which the mirror must make visible: an
            # intermittent upstream error otherwise leaves no trace at all.
            await self._send(writer, "500 Internal Server Error",
                             {"content-type": "application/json"}, b'{"detail":"boom"}')
        elif path == "/backend-api/ecosystem/redirect":
            # An allowed path that redirects, because a redirect is rewritten and
            # followed-by-nobody: the test needs one on the whitelist.
            await self._send(writer, "302 Found",
                             {"location": "https://chatgpt.com/after"}, b"")
        elif path == "/backend-api/estuary/content":
            # 一张附件缩略图。字节里既有 `\u`（筛查的触发条件之一）也有官方
            # 主机名（改写会命中），所以这条同时盯着「别解码」和「别改写」。
            await self._send(writer, "200 OK",
                             {"content-type": "image/png"}, ESTUARY_PNG)
        elif path == "/sandbox-page":
            await self._send(writer, "200 OK",
                             {"content-type": "text/html; charset=utf-8"}, SANDBOX_PAGE)
        elif base == "/backend-api/ecosystem/widget":
            await self._send(writer, "200 OK", {"content-type": "application/json"}, WIDGET)
        elif path.startswith("/backend-api/conversation/") and base != "/backend-api/conversation/init":
            # 一条对话的正文。**形状照真机那份量出来的**（见 `mirror/reader.py`）：
            # mapping 的键是 uuid、和先后无关，所以顺序只能由 create_time 决定——
            # 假上游故意把键的字典序和真实先后**反过来**，好让「按字典序排」那种
            # 实现当场现形。
            await self._send(writer, "200 OK", {"content-type": "application/json"},
                             CONVERSATION_BODY)
        elif path == "/backend-api/wham/usage":
            self.work_usage_calls += 1
            await self._send(writer, "200 OK", {"content-type": "application/json"},
                             json.dumps(self.work_usage).encode())
        elif path == "/backend-api/conversation/init":
            # The allowances, as upstream reports them: three uploads in the
            # window, so three seats get one each and the arithmetic is visible.
            # Spending lowers it, the way the real account does.
            left = max(0, 3 - self.uploads)
            await self._send(writer, "200 OK", {"content-type": "application/json"},
                             LIMITS.replace(b'"remaining":3',
                                            b'"remaining":' + str(left).encode()))
        elif path == "/backend-api/files":
            self.uploads += 1
            # **真实的形状**：`upload_url` 指向上游自己的 blob 主机（实测
            # 2026-10-16 是 `sdmntpr<region>.oaiusercontent.com`），路径后面挂着
            # 签名。镜像要把这条 URL 搬到自己域上，浏览器才 PUT 得出去。
            await self._send(writer, "200 OK", {"content-type": "application/json"},
                             b'{"file_id":"file_1","status":"success","upload_url":'
                             b'"https://sdmntprcentralus.oaiusercontent.com/files/000000/raw'
                             b'?sv=2025-01-05&sig=abc123"}')
        elif path.startswith("/files/") or path == "/put":
            # blob 主机上的那一跳。地址里带 `__upload/<主机>/…` 时镜像会转到
            # `https://<主机>/…`，而那个名字在测试里解析不了——所以这一跳**没有**
            # 单元测试，靠真机走查覆盖（见 `test_upload_url_is_moved_onto_our_origin`）。
            await self._send(writer, "201 Created", {"content-type": "text/plain"}, b"")
        elif base == "/backend-api/subscriptions":
            await self._send(writer, "200 OK", {"content-type": "application/json"},
                             b'{"id":"sub-1","entitlement":{"subscription_id":"s-1",'
                             b'"has_active_subscription":true,"subscription_plan":"plus",'
                             b'"expires_at":"2027-01-09","renews_at":"2027-01-09",'
                             b'"billing_currency":"USD","discount":null,'
                             b'"applied_discounts":[]}}')
        elif base == "/backend-api/ps/plugins/installed":
            # The list field is named `plugins` here and `items` there, which is
            # the whole reason the rule names it per endpoint.
            await self._send(writer, "200 OK", {"content-type": "application/json"},
                             b'{"pagination":{},"plugins":[{"id":"p-1"},{"id":"p-2"}]}')
        elif base == "/backend-api/gizmos/snorlax/sidebar":
            # Measured shape (2026-11-22): the project id lives two levels down
            # (`items[].gizmo.gizmo.id`), and the top-level `gizmos` field is
            # not a collection of projects.
            await self._send(writer, "200 OK", {"content-type": "application/json"},
                             b'{"items":[{"gizmo":{"gizmo":{"id":"g-1"}}},'
                             b'{"gizmo":{"gizmo":{"id":"g-new"}}}],"cursor":null}')
        elif base == "/backend-api/projects":
            # Creation response measured 2026-11-22: the project id is two
            # levels down, and this is the only moment it exists. No test reads
            # the GET form of this path, so one body serves both without a
            # per-method branch (which would also break the `_respond` hook).
            await self._send(writer, "200 OK", {"content-type": "application/json"},
                             b'{"resource":{"gizmo":{"gizmo":{"id":"g-new"}}}}')
        elif base in ("/backend-api/files/library",
                      "/backend-api/files/library/nodes",
                      "/backend-api/files/library/recents",
                      "/backend-api/files/library/directories/path"):
            # The library is a per-item list now. `file_1` is the file the
            # upload handshake claims for seat-1; the second row is unclaimed
            # and therefore the owner's.
            await self._send(writer, "200 OK", {"content-type": "application/json"},
                             b'{"items":[{"id":"libfile_1","file_id":"file_1",'
                             b'"origination_thread_id":"c1"},'
                             b'{"id":"libfile_2","file_id":"file_2",'
                             b'"origination_thread_id":"c2"}],"total":2}')
        elif base == "/backend-api/files/library/storage/usage":
            await self._send(writer, "200 OK", {"content-type": "application/json"},
                             b'{"used_bytes":1024,"total_bytes":1048576}')
        elif base == "/backend-api/apps/sources_dropdown":
            # The measured shape of the attachment-source list: the account's
            # sources sit in a **mapping** at `entities.access_sources`, and the
            # body has no `items` anywhere. The rule named `items`, so it could
            # not empty anything and refused — on every page load, 23 out of 23
            # measured calls, while upstream answered 200.
            await self._send(writer, "200 OK", {"content-type": "application/json"},
                             b'{"entities":{"access_sources":{"drive":{"id":"src-1"}}},'
                             b'"modes":{"drLegacy":{"capabilities":["a"]}}}')
        elif base == "/backend-api/apps/availability":
            # Measured: POST, the caller sends `{"app_ids":[…]}` and upstream
            # answers `{"apps":[…]}`, so the key is `apps`. Refusing it in the
            # meantime put five 403s on every page load.
            await self._send(writer, "200 OK", {"content-type": "application/json"},
                             b'{"apps":[{"app_id":"app-1","available":true}]}')
        elif base == "/backend-api/automations":
            # `a-1` belongs to `c1` (unclaimed, owner); `a-new` belongs to
            # `c-new`, the conversation a send claims for seat-1.
            await self._send(writer, "200 OK", {"content-type": "application/json"},
                             b'{"items":[{"id":"a-1","conversation_id":"c1"},'
                             b'{"id":"a-new","conversation_id":"c-new"}],"cursor":null}')
        elif base == "/backend-api/automations/save":
            await self._send(writer, "200 OK", {"content-type": "application/json"},
                             b'{"id":"a-new","conversation_id":"c-new"}')
        elif base in ("/backend-api/automations/set_status",
                      "/backend-api/automations/remove"):
            await self._send(writer, "200 OK", {"content-type": "application/json"},
                             b'{"ok":true}')
        elif base == "/backend-api/gizmos/bootstrap":
            # Measured from the refusal log: the body's key is `gizmos`.
            await self._send(writer, "200 OK", {"content-type": "application/json"},
                             b'{"gizmos":[{"id":"g-1"}],"total":1}')
        elif base == "/backend-api/aip/connectors/links/list_accessible":
            # Measured: the list field is `links`. POST, and the body upstream
            # wants is `{"principals":[…]}`, which is upstream's schema rather
            # than ours — the mirror passes the caller's body through untouched.
            await self._send(writer, "200 OK", {"content-type": "application/json"},
                             b'{"links":[{"id":"link-1","name":"Drive"}]}')
        elif base == "/backend-api/aip/first-party/eligibility":
            # Measured: flags only. There is no collection in this body, which is
            # why its rule is "keep" — it exists to shadow the coarse `aip/` rule,
            # and refusing it put an error on a page that was otherwise fine.
            await self._send(writer, "200 OK", {"content-type": "application/json"},
                             b'{"health":false,"finances":true,'
                             b'"health_eligibility":{"status":"off","sidebar_visible":false}}')
        elif base == "/backend-api/my/recent/image_gen":
            await self._send(writer, "200 OK", {"content-type": "application/json"}, IMAGES)
        elif base.startswith("/backend-api/conversations/"):
            await self._send(writer, "200 OK", {"content-type": "application/json"},
                             b'{"id":"' + base.rsplit("/", 1)[1].encode() + b'"}')
        elif base == "/backend-api/conversations":
            await self._send(writer, "200 OK", {"content-type": "application/json"},
                             CONVERSATIONS)
        elif path == "/backend-api/f/conversation":
            await self._sse(writer)
        else:
            await self._send(writer, "404 Not Found", {"content-type": "application/json"},
                             b'{"detail":"not found"}')

    async def _sse(self, writer: asyncio.StreamWriter) -> None:
        writer.write(b"HTTP/1.1 200 OK\r\n"
                     b"content-type: text/event-stream\r\n"
                     b"cache-control: no-cache\r\n\r\n")
        await writer.drain()
        # **头回了、但一个字也不发**：规格里「上游一直不出字」就是这个形状。
        # 把睡眠放在头**之后**是关键——放在头之前的话，卡住的是「等响应头」，
        # 而 `app._first_token_watchdog` 守的是头之后那一段（流已经建立、
        # 但没有第一个字节）。两者看起来都是「没反应」，修的不是同一个地方。
        if self.stall_seconds:
            await asyncio.sleep(self.stall_seconds)
        for index, token in enumerate(STREAM_TOKENS):
            frame = json.dumps(
                {"p": "", "o": "add",
                 "v": {"delta": token, "url": "https://chatgpt.com/c/abc",
                       # The mark a real turn carries once a picture exists. It is
                       # the only place an image_gen is ever announced, which is
                       # why the seat is charged from the stream.
                       **({"image_gen": {"prompt": "a picture"}} if self.image_gen
                          and index == 0 else {})},
                 **({"conversation_id": NEW_CONVERSATION_ID} if index == 1 else {})},
                separators=(",", ":"),
            )
            writer.write(f"data: {frame}\n\n".encode())
            await writer.drain()
            await asyncio.sleep(STREAM_GAP)
        writer.write(b"data: [DONE]\n\n")
        await writer.drain()
