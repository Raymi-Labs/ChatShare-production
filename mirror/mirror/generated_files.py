"""Attribute generated downloads using an already-authorized conversation.

A signed storage URL is not a seat grant. Only the successful interpreter
response may introduce its file id; the storage route keeps its ownership guard.
"""
import json
import logging
import re
import asyncio
import time
from collections import OrderedDict
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit


_ROUTE = re.compile(r'backend-api/conversation/([A-Za-z0-9_-]{1,128})/interpreter/download')


def producing_message(history, conversation, message_id, path):
    """Use evidence from this reply's own turn, never a search of the account."""
    if not isinstance(history, dict) or history.get('conversation_id') != conversation:
        return None
    mapping = history.get('mapping')
    if not isinstance(mapping, dict):
        return None
    node = mapping.get(message_id)
    message = node.get('message') if isinstance(node, dict) else None
    if (not isinstance(message, dict) or message.get('id') != message_id
            or message.get('author', {}).get('role') != 'assistant'):
        return None
    content = message.get('content') or {}
    parts = content.get('parts') or []
    if not any(isinstance(p, str) and 'sandbox:' + path in p for p in parts):
        return None
    seen = {message_id}
    for _ in range(128):
        parent = node.get('parent')
        if not isinstance(parent, str) or parent in seen:
            return None
        seen.add(parent)
        node = mapping.get(parent)
        if not isinstance(node, dict):
            return None
        message = node.get('message') or {}
        if message.get('id') != parent:
            return None
        author = message.get('author') or {}
        if author.get('role') == 'user':
            return None
        content = message.get('content') or {}
        result = (message.get('metadata') or {}).get('aggregate_result') or {}
        if (author.get('role') == 'tool' and author.get('name') in ('python', 'python_user_visible', 'container.exec')
                and message.get('status') == 'finished_successfully'
                and content.get('content_type') == 'execution_output'
                and result.get('status') == 'success'):
            output = content.get('text')
            if isinstance(output, str) and re.search(
                    r'(?<![\w/.-])' + re.escape(path) + r'(?![\w/.-])', output):
                return parent
    return None


def _context_cache(gate):
    if not hasattr(gate, '_generated_context_cache'):
        gate._generated_context_cache = OrderedDict()
        gate._generated_context_lock = asyncio.Lock()
    return gate._generated_context_cache


def _remember(cache, key, candidate):
    cache[key] = (time.monotonic(), candidate)
    cache.move_to_end(key)
    while len(cache) > 64:
        cache.popitem(last=False)


def remember_contexts(gate, book, seat, history):
    """Reuse a history GET already paid for by the page; keep only references."""
    if not isinstance(history, dict):
        return
    conversation, mapping = history.get('conversation_id'), history.get('mapping')
    if not isinstance(conversation, str) or not book.owns(conversation, seat) or not isinstance(mapping, dict):
        return
    cache = _context_cache(gate)
    for node in mapping.values():
        message = node.get('message') if isinstance(node, dict) else None
        if not isinstance(message, dict) or (message.get('author') or {}).get('role') != 'assistant':
            continue
        parts = (message.get('content') or {}).get('parts') or []
        for part in parts:
            if not isinstance(part, str):
                continue
            for sandbox in re.findall(r'\]\(sandbox:(/mnt/data/[^)\r\n]{1,1014})\)', part):
                candidate = producing_message(history, conversation, message.get('id'), sandbox)
                if candidate:
                    _remember(cache, (getattr(book, 'scope', seat), conversation, message['id'], sandbox), candidate)


async def recover_context(worker, book, seat, path, method, query, status, raw, read):
    """One evidence-backed GET replay for upstream's wrong-message 404 only.

    No bytes/URLs are cached. History budget/cooldown and downstream file ACLs
    remain authoritative. Cache missing evidence briefly to bound repeated clicks.
    """
    from . import public_tasks, observability as obs
    from curl_cffi.requests import RequestsError
    route = _ROUTE.fullmatch(path)
    if route is None or method != 'GET' or status != 404 or seat is None:
        return None
    try:
        if json.loads(raw) != {'detail': 'Library file not found'}:
            return None
        params = parse_qs(query, keep_blank_values=True)
        required = {'message_id', 'sandbox_path'}
        if (not required <= set(params) or set(params) - required - {'download_intent'}
                or any(len(v) != 1 for v in params.values())
                or ('download_intent' in params and params['download_intent'][0] not in ('true', 'false'))):
            return None
        message_id, sandbox = params['message_id'][0], params['sandbox_path'][0]
        if (not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', message_id)
                or not sandbox.startswith('/mnt/data/') or len(sandbox) > 1024
                or any(ord(c) < 32 for c in sandbox) or '\\' in sandbox
                or any(p in ('.', '..', '') for p in sandbox.split('/')[1:])):
            return None
    except (ValueError, UnicodeError):
        return None
    conversation = route[1]
    if not book.owns(conversation, seat):
        return None
    gate = worker.gate
    cache = _context_cache(gate)
    key = (getattr(book, 'scope', seat), conversation, message_id, sandbox)
    try:
        async with gate._generated_context_lock:
            cached = cache.get(key)
            if cached is not None and time.monotonic() - cached[0] < 60:
                candidate = cached[1]
            else:
                history = await public_tasks.read_chat_history(worker, conversation)
                candidate = producing_message(history, conversation, message_id, sandbox)
                _remember(cache, key, candidate)
        if candidate is None or not book.owns(conversation, seat):
            obs.emit('response', 'download.context_unresolved', status=404,
                     ok=False,
                     detail='sandbox context; no matching successful tool in current turn')
            return None
        replacement = urlencode([(k, candidate if k == 'message_id' else v)
                                  for k, v in parse_qsl(query, keep_blank_values=True)])
        origin = gate.settings.upstream_origin
        token = await gate.access_token()
        headers = gate.outbound_headers({'accept': 'application/json'}, 'GET', origin,
                                        authorization=f'Bearer {token}' if token else None)
        upstream = await gate.open(method='GET', url=f'{origin}/{path}?{replacement}',
                                   headers=headers, body=b'', learn=False)
        try:
            body = await read(upstream)
            data = json.loads(body)
            success = (upstream.status == 200 and isinstance(data, dict)
                       and data.get('status') == 'success' and isinstance(data.get('download_url'), str))
            obs.emit('response', 'download.context_recovered' if success else 'download.context_unresolved',
                     status=upstream.status, ok=success, detail='sandbox context; single tool-message descriptor replay')
            return (upstream, body) if success else None
        finally:
            await upstream.close()
    except (public_tasks.RecoveryUnavailable, RequestsError, TimeoutError, ValueError, UnicodeError):
        obs.emit('response', 'download.context_unavailable', status=404,
                 ok=False,
                 detail='sandbox context; history unavailable or invalid; original response preserved')
        return None


def observe_descriptor(path, method, status, raw, origin, book, seat):
    route = _ROUTE.fullmatch(path)
    if (route is None or method != 'GET' or status != 200 or seat is None
            or not book.owns(route[1], seat)):
        return
    try:
        data = json.loads(raw)
        url = data.get('download_url') if isinstance(data, dict) else None
        if not isinstance(url, str) or data.get('status') != 'success':
            return
        target, source = urlsplit(url), urlsplit(origin)
        if (target.scheme != source.scheme or target.netloc != source.netloc
                or target.username is not None or target.password is not None
                or target.fragment or target.path != '/backend-api/estuary/content'):
            return
        ids = parse_qs(target.query, keep_blank_values=True).get('id', [])
        if len(ids) != 1 or not re.fullmatch(r'file[-_][A-Za-z0-9_-]{1,123}', ids[0]):
            return
    except (ValueError, UnicodeError):
        return
    book.claim(ids[0], seat)


def observe_image_message(book, seat, parent, message, *, live=False):
    """Only structural tool output of an owned conversation creates images.

    User text/attachments and arbitrary file-like strings are not evidence.
    First-writer ownership in the bound ledger prevents stealing existing files.
    """
    if (seat is None or not isinstance(parent, str) or not book.owns(parent, seat)
            or not isinstance(message, dict)
            or not isinstance(message.get('author'), dict)
            or message['author'].get('role') != 'tool'):
        return
    content = message.get('content')
    if not isinstance(content, dict):
        return
    # An image asset may be delivered before the tool's final status. The
    # browser downloads it immediately; waiting for tool completion makes that
    # first download fail locally and leaves the client with a gray placeholder.
    # Only live, structural image output is eligible early. History and Python
    # execution output still require successful completion.
    preview = (live and message.get('status') == 'in_progress'
               and content.get('content_type') == 'multimodal_text')
    if message.get('status') != 'finished_successfully' and not preview:
        return
    pointers = []
    if content.get('content_type') == 'multimodal_text':
        parts = content.get('parts')
        pointers = [part.get('asset_pointer') for part in parts if isinstance(part, dict)
                    and part.get('content_type') == 'image_asset_pointer'] if isinstance(parts, list) else []
    elif (content.get('content_type') == 'execution_output'
          and message['author'].get('name') in ('python', 'python_user_visible')):
        metadata = message.get('metadata')
        result = metadata.get('aggregate_result') if isinstance(metadata, dict) else None
        if not isinstance(result, dict) or result.get('status') != 'success':
            return
        outputs = result.get('messages')
        pointers = [item.get('image_url') for item in outputs if isinstance(item, dict)
                    and item.get('message_type') == 'image'
                    and item.get('sender') == 'server'] if isinstance(outputs, list) else []
    for pointer in pointers:
        if not isinstance(pointer, str):
            continue
        match = re.fullmatch(r'(?:sediment|file-service)://(file[-_][A-Za-z0-9_-]{1,123})', pointer)
        if match:
            claimed = book.claim(match[1], seat)
            if claimed and preview:
                logging.getLogger(__name__).info('registered live image before tool completion')


def observe_images_history(book, seat, history):
    if not isinstance(history, dict):
        return
    parent = history.get('conversation_id')
    messages = history.get('messages')
    for message in messages if isinstance(messages, list) else []:
        observe_image_message(book, seat, parent, message)
    mapping = history.get('mapping')
    if isinstance(mapping, dict):
        for node in mapping.values():
            if isinstance(node, dict):
                observe_image_message(book, seat, parent, node.get('message'))


async def observe_images_stream(source, book, seat):
    """Observe complete root envelopes before forwarding their image references.

    SSE patches/text are deliberately not interpreted as ownership. The observed
    current protocol sends generated tool images as a full root-add message.
    """
    limit = 1024 * 1024
    pending = b''
    dropping = False
    async for chunk in source:
        # Bound retained memory even if a transport hands us one huge chunk.
        # This observer may decline evidence; it must not truncate a valid send.
        for offset in range(0, len(chunk), 8192):
            pending += chunk[offset:offset + 8192]
            while match := re.search(rb'\r?\n\r?\n', pending):
                frame, pending = pending[:match.start()], pending[match.end():]
                if dropping or len(frame) > limit:
                    dropping = False
                    continue
                data = b'\n'.join(line[5:].lstrip() for line in frame.splitlines()
                                  if line.startswith(b'data:'))
                try:
                    event = json.loads(data)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(event, dict):
                    continue
                if ('message' not in event and isinstance(event.get('v'), dict)
                        and event.get('p', '') == '' and event.get('o', 'add') == 'add'):
                    event = event['v']
                observe_image_message(book, seat, event.get('conversation_id'),
                                      event.get('message'), live=True)
            if dropping or len(pending) > limit:
                dropping = True
                # Longest incomplete separator is CR LF CR. Never interpret
                # the tail of an oversized event as a new trusted message.
                pending = pending[-3:]
        yield chunk
