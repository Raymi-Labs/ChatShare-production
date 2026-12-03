"""Relay the official frontend's user socket through the mirror.

Measured 2026-09-14 (blocker B8): a turn that upstream hands off is delivered
over the WebSocket that ``GET /backend-api/celsius/ws/user`` advertises.  The
official frontend opens that socket **directly, at the upstream host** -- while
the entire premise of this product is that the user cannot reach the upstream.

In one instrumented session (WebSocket patched before document load, one turn
at the composer's default setting) the socket was constructed five times over
about fifty seconds and never fired ``open``, ``error`` or ``close``.  A manual
``new WebSocket(...)`` to the same host sat at ``readyState`` 0 (CONNECTING)
for the whole observation window: the packets are dropped, not refused, so the
browser never learns the connection failed and simply retries.  The handoff's
``subscribe_ws_topic`` option can therefore never be taken, and the turn dies on
screen as "Something went wrong" -- at the *default* thinking effort.

So the socket terminates here instead.  The response that advertises it is
rewritten to point at this host, and this route relays frames to the real
upstream socket.

Outbound frames are limited to the observed Celsius pubsub command shapes.
Unknown commands and binary frames close with 1008 before forwarding. Inbound
events still pass through; this is not a resource-ownership isolation boundary.

Egress goes through the same per-account SOCKS proxy and browser fingerprint as
the HTTP path (``chatgpt/fp.get_fp``), using curl_cffi -- which speaks SOCKS
natively and is already a dependency.  No new dependency, and no second egress
path to keep in sync.
"""

import asyncio
from contextlib import closing
import hashlib
import json
import time

from fastapi import HTTPException, WebSocket, WebSocketDisconnect
from urllib.parse import urlsplit
import re

from utils import chat_sessions, store

from app import app
from chatgpt.fp import get_fp
from curl_cffi.requests import AsyncSession
from utils.client_ip import request_scheme as _request_scheme
from utils.configs import pick_chatgpt_base_url, UpstreamNotConfigured
from utils.Logger import logger
import utils.globals as globals

# Paid sockets use opaque server references under this path. Legacy sockets
# retain the upstream path/query shape while keeping egress on the mirror.
RELAY_PATH_PREFIX = "/backend-api/celsius/ws-relay"

# The upstream expects a browser origin on the socket handshake.
_UPSTREAM_ORIGIN = "https://chatgpt.com"

_ACCEPT_TIMEOUT = 20.0
_IDLE_TIMEOUT = 300.0
_RECHECK_SECONDS = 1.0


def _anon(value: str) -> str:
    """Stable anonymous identifier for the log: correlatable, not reversible.

    The same convention ``f_conversation`` uses for its ``account=`` field, so a
    handed-off turn and the socket that carries the rest of it can be read
    together without either log line naming a credential.
    """
    return hashlib.sha256(value.encode()).hexdigest()[:8] if value else "-"


def _upstream_ws_base() -> str:
    """The upstream's socket origin, derived from the configured HTTP origin.

    Upstream serves its socket from ``ws.<base host>``; deriving it here keeps
    the host out of the code and out of the advertised URL (the frontend only
    ever learns this mirror's host).
    """
    base = pick_chatgpt_base_url()
    host = base.split("://", 1)[-1].split("/", 1)[0]
    if host.startswith("ws."):
        return f"wss://{host}"
    return f"wss://ws.{host}"


def _trusted_socket_url(value):
    """Only the configured upstream socket origin; never follow browser URLs."""
    if not isinstance(value, str) or len(value) > 8192 or any(ord(c) < 32 for c in value):
        return False
    try:
        parsed, expected = urlsplit(value), urlsplit(_upstream_ws_base())
        return (parsed.scheme == 'wss' and parsed.netloc == expected.netloc
                and not parsed.username and not parsed.password and not parsed.fragment
                and parsed.path.startswith('/') and '\\' not in value)
    except (ValueError, UpstreamNotConfigured):
        return False


def advertised_websocket_url(upstream_url: str, request) -> str:
    """Rewrite an upstream socket URL to point at this mirror.

    Paid sessions receive an opaque host-bound server reference; upstream
    capabilities never enter their URL. In legacy mode only the origin changes.
    Path and query are carried through verbatim, so
    the relay reproduces the upstream URL by concatenation and needs no
    knowledge of either.  The scheme follows **the browser's** scheme, which is
    not ``request.url.scheme`` behind a TLS-terminating proxy -- the same
    question ``utils.client_ip.request_scheme`` answers, and that module's
    docstring says why it is deliberately not the stricter rule mailer uses for
    links other people click.  Measured on production 2026-09-14: page
    ``https:``, advertised ``ws:``, seven constructions on the page side and not
    one ``open``/``error``/``close`` -- mixed content is refused synchronously,
    so the caller sees a socket that neither opens nor reports anything.

    The HTTP route that serves this value lives in ``gateway/backend.py``,
    among the explicit routes -- deliberately *not* here.  A route registered
    by module import can land after the greedy catch-all if anything imports
    this module first, and then it silently never matches.  This module is
    imported for its WebSocket route, which no HTTP route can shadow.
    """
    from gateway.chat_access import current
    if current():
        if not _trusted_socket_url(upstream_url):
            raise HTTPException(502, 'Chat socket unavailable')
        host = request.headers.get('host', '')
        reference = chat_sessions.issue_socket_reference(
            request.cookies.get('__Host-chatshare-session', ''), host, upstream_url)
        if reference is None:
            raise HTTPException(401, 'Chat session required')
        from gateway.history_continuity import bind_socket
        bind_socket(reference, current())
        return f'wss://{host}{RELAY_PATH_PREFIX}/ref/{reference}'
    if not upstream_url or "://" not in upstream_url:
        return upstream_url
    scheme, rest = upstream_url.split("://", 1)
    if scheme not in ("ws", "wss"):
        return upstream_url
    path_and_query = rest.split("/", 1)[1] if "/" in rest else ""
    host = request.headers.get("host") or request.url.netloc
    our_scheme = "wss" if _request_scheme(request) == "https" else "ws"
    return f"{our_scheme}://{host}{RELAY_PATH_PREFIX}/{path_and_query}"


def rewrite_control_socket_urls(content, *, path, request):
    """Rewrite measured metadata only after the caller authorizes a research control."""
    if path.strip('/') not in ('backend-api/ecosystem/call_mcp', 'backend-alt/ecosystem/call_mcp'):
        return content
    try:
        payload = json.loads(content)
    except (TypeError, ValueError, UnicodeError):
        return content
    if not isinstance(payload, dict):
        return content
    controls = [payload[key] for key in ('_meta', 'meta')
                if isinstance(payload.get(key), dict) and payload[key].get('websocket_url') is not None]
    if not controls:
        return content
    # Validate both aliases before issuing any server reference. Report text and
    # structured content are data and are deliberately outside this projection.
    if any(not _trusted_socket_url(control['websocket_url']) for control in controls):
        raise HTTPException(502, 'Chat socket unavailable')
    references = {}
    for control in controls:
        upstream = control['websocket_url']
        if upstream not in references:
            references[upstream] = advertised_websocket_url(upstream, request)
        control['websocket_url'] = references[upstream]
    rewritten = json.dumps(payload, ensure_ascii=False)
    return rewritten.encode('utf-8') if isinstance(content, bytes) else rewritten


def rewrite_history_socket_urls(content, *, path, request):
    """Rewrite only the measured SDK capability field in parent history JSON.

    History can contain a message, a messages list or the older mapping of
    message nodes. This is deliberately not a recursive URL walk: quoted URLs,
    report text, widget state and conversation/message/research IDs are data.
    Paid and trial ChatAccess use the same opaque-reference issuer as Celsius;
    the raw upstream capability stays in the server-side reference store.
    """
    parts = path.strip('/').split('/')
    if (len(parts) != 3 or parts[0] not in ('backend-api', 'backend-alt')
            or parts[1] not in ('conversation', 'conversations') or not parts[2]):
        return content
    try:
        payload = json.loads(content)
    except (TypeError, ValueError, UnicodeError):
        return content
    messages = []
    if isinstance(payload, list):
        messages.extend(payload)
    elif isinstance(payload, dict):
        messages.append(payload)
        if isinstance(payload.get('message'), dict):
            messages.append(payload['message'])
        if isinstance(payload.get('messages'), list):
            messages.extend(payload['messages'])
        if isinstance(payload.get('mapping'), dict):
            messages.extend(node.get('message') for node in payload['mapping'].values() if isinstance(node, dict))
    changed = False
    for message in messages:
        if not isinstance(message, dict):
            continue
        metadata = message.get('metadata')
        sdk = metadata.get('chatgpt_sdk') if isinstance(metadata, dict) else None
        control = sdk.get('tool_response_metadata') if isinstance(sdk, dict) else None
        if not isinstance(control, dict) or control.get('websocket_url') is None:
            continue
        old = control['websocket_url']
        replacement = advertised_websocket_url(old, request)
        if replacement != old:
            control['websocket_url'] = replacement
            changed = True
    if not changed:
        return content
    rewritten = json.dumps(payload, ensure_ascii=False)
    return rewritten.encode('utf-8') if isinstance(content, bytes) else rewritten


async def _account_egress(seed: str):
    """(account token, proxy, impersonate) for a Seed, or (None, None, None)."""
    entry = globals.seed_map.get(seed)
    account_token = (entry or {}).get("token") if isinstance(entry, dict) else None
    if not account_token:
        return None, None, None
    try:
        fp = get_fp(account_token).copy()
    except Exception as e:
        logger.warning(f"[ws_relay] fingerprint lookup failed: {type(e).__name__}")
        return account_token, None, "safari15_3"
    return account_token, fp.get("proxy_url"), fp.pop("impersonate", "safari15_3")



def _unique_object(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate pubsub field")
        result[key] = value
    return result


def _presence(command):
    return (isinstance(command, dict) and set(command) == {"type", "state"}
            and command.get("type") == "presence"
            and command.get("state") in ("foreground", "background"))


def is_pubsub_frame(text: str) -> bool:
    """Exact observed command envelopes; inspect a whole batch before sending."""
    try:
        batch = json.loads(text, object_pairs_hook=_unique_object)
    except (ValueError, TypeError, RecursionError):
        return False
    if not isinstance(batch, list):
        return False
    for item in batch:
        if (not isinstance(item, dict) or set(item) != {"id", "command"}
                or type(item["id"]) is not int):
            return False
        command = item["command"]
        if not isinstance(command, dict):
            return False
        kind = command.get("type")
        if kind == "connect":
            # The research iframe omits presence; the parent includes it.
            if (set(command) not in ({"type"}, {"type", "presence"})
                    or ("presence" in command and not _presence(command["presence"]))):
                return False
        elif kind == "presence":
            if not _presence(command):
                return False
        elif kind in ("subscribe", "unsubscribe"):
            allowed = {"type", "topic_id"} | ({"offset"} if kind == "subscribe" else set())
            if (not {"type", "topic_id"} <= set(command) <= allowed
                    or not isinstance(command["topic_id"], str) or not command["topic_id"]):
                return False
            if "offset" in command and type(command["offset"]) not in (str, int):
                return False
        else:
            return False
    return True


async def _client_to_upstream(client: WebSocket, upstream, counts, authorize=None):
    while True:
        message = await client.receive()
        kind = message.get("type")
        if kind == "websocket.disconnect":
            raise WebSocketDisconnect(code=message.get("code", 1000))
        if authorize is not None:
            await authorize()
        text = message.get("text")
        if text is not None and message.get("bytes") is None and is_pubsub_frame(text):
            if authorize is not None and not _known_topics_owned(text):
                await client.close(code=1008, reason="Conversation not available")
                raise WebSocketDisconnect(code=1008)
            await upstream.send_str(text)
            counts["to_upstream_frames"] += 1
            counts["to_upstream_bytes"] += len(text)
            continue
        await client.close(code=1008, reason="Unsupported socket command")
        raise WebSocketDisconnect(code=1008)


async def _upstream_to_client(upstream, client: WebSocket, counts, authorize=None):
    while True:
        data, _flags = await upstream.recv(timeout=_IDLE_TIMEOUT)
        if not data:
            return
        if authorize is not None:
            await authorize()
        try:
            await client.send_text(data.decode("utf-8"))
        except UnicodeDecodeError:
            await client.send_bytes(data)
        counts["to_client_frames"] += 1
        counts["to_client_bytes"] += len(data)


def _known_topics_owned(text):
    """Refuse UUIDs naming an already-known foreign conversation.

    Celsius topic envelopes are not fully mapped to resource ownership yet;
    this check does not pretend unknown topics or incoming events are isolated.
    """
    from gateway.chat_access import current
    context = current()
    for item in json.loads(text):
        topic = item['command'].get('topic_id', '')
        for cid in re.findall(r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}', topic):
            with closing(store._connect()) as conn:
                row = conn.execute('SELECT seed,account FROM conversations WHERE conv_id=?', (cid,)).fetchone()
            if row and row != (context.owner, context.account_id):
                return False
    return True


async def _watch_authorization(authorize):
    while True:
        await asyncio.sleep(_RECHECK_SECONDS)
        await authorize()


async def _relay_frames(websocket, upstream, counts, authorize):
    pumps = [asyncio.create_task(_client_to_upstream(websocket, upstream, counts, authorize)),
             asyncio.create_task(_upstream_to_client(upstream, websocket, counts, authorize))]
    if authorize is not None:
        pumps.append(asyncio.create_task(_watch_authorization(authorize)))
    try:
        done, _ = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            exc = task.exception()
            if exc and not isinstance(exc, WebSocketDisconnect):
                logger.info(f"[ws_relay] relay ended: {type(exc).__name__}")
    finally:
        for task in pumps:
            if not task.done():
                task.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)


@app.websocket(f"{RELAY_PATH_PREFIX}/{{rest:path}}")
async def relay_user_socket(websocket: WebSocket, rest: str):
    """Relay proven client pubsub commands and upstream events.

    Paid callers need a live Chat session and its server-issued reference.
    Legacy callers need a bound Seed; anonymous callers are refused.
    """
    from gateway.chat_access import current, credential
    context = current()
    authorize = None
    if context is not None:
        host = websocket.headers.get('host', '')
        secret = websocket.cookies.get('__Host-chatshare-session', '')
        if not rest.startswith('ref/') or websocket.url.query:
            await websocket.close(code=1008)
            return
        try:
            upstream_url = chat_sessions.resolve_socket_reference(rest[4:], secret, host)
            if upstream_url is None or not _trusted_socket_url(upstream_url):
                from utils.diagnostics import bind
                bind(reason='socket_reference_invalid')
                await websocket.close(code=1008)
                return
            account_token = credential()
            fp = get_fp(account_token).copy()
            proxy_url = fp.get('proxy_url')
            from utils.diagnostics import bind
            bind(proxy_id=hashlib.sha256((proxy_url or 'direct').encode()).hexdigest()[:16])
            if proxy_url:
                proxy_url = proxy_url.replace('{}', hashlib.md5(account_token.encode()).hexdigest())
            impersonate = fp.get('impersonate', 'safari15_3')
        except (store.StoreError, HTTPException):
            from utils.diagnostics import bind
            bind(reason='socket_credential_unavailable')
            await websocket.close(code=1008)
            return

        async def authorize():
            try:
                from gateway.chat_access import authorization_context, ChatAccess
                from gateway.history_continuity import select
                live = chat_sessions.authorize_session(secret, host)
                base = authorization_context() or context
                valid = bool(live and ChatAccess(**live) == base
                             and select(base, context.source_conversation_id) == context)
                if valid:
                    credential()
            except (store.StoreError, HTTPException):
                valid = False
            if not valid:
                try:
                    await websocket.close(code=1008, reason='Chat session no longer available')
                except RuntimeError:
                    pass  # Another pump closed this revoked connection first.
                raise WebSocketDisconnect(code=1008)
    else:
        seed = (websocket.cookies.get('token') or '').strip()
        if not seed:
            logger.warning('[ws_relay] no Seed cookie on the socket request; refusing')
            await websocket.close(code=1008)
            return
        account_token, proxy_url, impersonate = await _account_egress(seed)
        if not account_token:
            logger.info('[ws_relay] no bound account for this Seed; refusing')
            await websocket.close(code=1011)
            return
        try:
            base = _upstream_ws_base()
        except UpstreamNotConfigured:
            logger.info('[ws_relay] no upstream configured; refusing')
            await websocket.close(code=1011)
            return
        upstream_url = f'{base}/{rest}'
        if websocket.url.query:
            upstream_url += '?' + websocket.url.query

    # Counted only after a send has returned, so "delivered to the client" means
    # the frame really left this process.  Nothing here is a credential: the
    # socket's own URL carries the upstream verify token and is never logged.
    counts = {"to_client_frames": 0, "to_client_bytes": 0,
              "to_upstream_frames": 0, "to_upstream_bytes": 0}
    started = time.monotonic()
    account = _anon(account_token)
    upstream_connected = False

    await websocket.accept()
    try:
        session = AsyncSession(proxy=proxy_url, impersonate=impersonate)
    except Exception as e:
        logger.warning(f"[ws_relay] session for upstream socket failed: {type(e).__name__}")
        await websocket.close(code=1011)
        return

    try:
        async with session:
            async with session.ws_connect(
                    upstream_url,
                    headers={"Origin": _UPSTREAM_ORIGIN},
                    timeout=_ACCEPT_TIMEOUT, allow_redirects=False) as upstream:
                # The relay used to be silent on success, so "the socket works"
                # and "the socket carries nothing" were the same observation.
                # This line is what makes the difference visible: it is the only
                # evidence, on this side, that a handed-off turn has anywhere to
                # land.
                upstream_connected = True
                from utils.diagnostics import event
                event('socket_upstream_connected')
                logger.info(f"[ws_relay] phase=connected account={account} "
                            f"elapsed_ms={int((time.monotonic() - started) * 1000)}")
                if authorize is not None:
                    await authorize()
                await _relay_frames(websocket, upstream, counts, authorize)
    except WebSocketDisconnect:
        pass
    except Exception as e:
        # Never log the URL: it carries the upstream verify token.
        from utils.diagnostics import event
        event('socket_upstream_failed', error_type=type(e).__name__)
        logger.info(f"[ws_relay] upstream socket failed: {type(e).__name__}")
    finally:
        from utils.diagnostics import event
        event('socket_relay_end', outcome='connected' if upstream_connected else 'failed',
              to_client_frames=counts['to_client_frames'], to_upstream_frames=counts['to_upstream_frames'])
        # One line per socket, always, in counts only.  A relay that connects and
        # delivers nothing is the state a handed-off turn dies in, and until this
        # line existed it was indistinguishable from one that answered.
        logger.info(f"[ws_relay] phase=closed account={account} "
                    f"upstream={'connected' if upstream_connected else 'failed'} "
                    f"to_client_frames={counts['to_client_frames']} "
                    f"to_client_bytes={counts['to_client_bytes']} "
                    f"to_upstream_frames={counts['to_upstream_frames']} "
                    f"to_upstream_bytes={counts['to_upstream_bytes']} "
                    f"elapsed_ms={int((time.monotonic() - started) * 1000)}")
        try:
            await websocket.close()
        except Exception:
            pass
