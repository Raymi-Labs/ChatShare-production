"""Attribute generated downloads using an already-authorized conversation.

A signed storage URL is not a seat grant. Only the successful interpreter
response may introduce its file id; the storage route keeps its ownership guard.
"""
import asyncio
import hashlib
import json
import logging
import re
import time
from collections import OrderedDict
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urljoin, urlsplit

_ROUTE = re.compile(r'backend-api/conversation/([A-Za-z0-9_-]{1,128})/interpreter/download')
CONTEXT_ERRORS = ('Library file not found', 'File not available')
EXECUTOR_FILE = re.compile(r'backend-api/conversation/([A-Za-z0-9_-]{1,128})/executor/file')
EXECUTOR_ARCHIVE_TYPES = {'application/zip', 'application/x-zip-compressed', 'application/octet-stream'}
SANDBOX_LINK = re.compile(r'\]\(sandbox:(/(?:mnt/data|workspace)/[^)\r\n]{1,1010})\)')


def sandbox_path_valid(path):
    return (path.startswith(('/mnt/data/', '/workspace/')) and len(path) <= 1024
            and not any(ord(ch) < 32 or ord(ch) == 127 or ch in '\\%?#' for ch in path)
            and not any(seg in ('', '.', '..') for seg in path.split('/')[1:]))


def executor_resource(path, query):
    """Derive a private ledger key from an exact, conversation-scoped file URL."""
    route = EXECUTOR_FILE.fullmatch(path)
    if route is None:
        return None
    fields = parse_qs(query, keep_blank_values=True, max_num_fields=2)
    if set(fields) != {'message_id', 'sandbox_path'} or any(len(values) != 1 for values in fields.values()):
        raise ValueError('invalid executor file query')
    message, sandbox = fields['message_id'][0], fields['sandbox_path'][0]
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', message) or not sandbox_path_valid(sandbox):
        raise ValueError('invalid executor file reference')
    data = json.dumps([route[1], message, sandbox], separators=(',', ':')).encode()
    return 'file_executor_' + hashlib.sha256(data).hexdigest()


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
    if not any(isinstance(p, str) and any(unquote(ref) == path for ref in SANDBOX_LINK.findall(p)) for p in parts):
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
            for link in SANDBOX_LINK.findall(part):
                sandbox = unquote(link)
                if not sandbox_path_valid(sandbox):
                    continue
                candidate = producing_message(history, conversation, message.get('id'), sandbox)
                if candidate:
                    _remember(cache, (getattr(book, 'scope', seat), conversation, message['id'], sandbox), candidate)


async def recover_context(worker, book, seat, path, method, query, status, raw, read):
    """One evidence-backed GET replay for upstream's wrong-message 404 only.

    No bytes/URLs are cached. History budget/cooldown and downstream file ACLs
    remain authoritative. Cache missing evidence briefly to bound repeated clicks.
    """
    from curl_cffi.requests import RequestsError

    from . import observability as obs
    from . import public_tasks
    route = _ROUTE.fullmatch(path)
    if route is None or method != 'GET' or status != 404 or seat is None:
        return None
    try:
        error = json.loads(raw)
        if not isinstance(error, dict) or set(error) != {'detail'} or error['detail'] not in CONTEXT_ERRORS:
            return None
        params = parse_qs(query, keep_blank_values=True)
        required = {'message_id', 'sandbox_path'}
        if (not required <= set(params) or set(params) - required - {'download_intent'}
                or any(len(v) != 1 for v in params.values())
                or ('download_intent' in params and params['download_intent'][0] not in ('true', 'false'))):
            return None
        message_id, sandbox = params['message_id'][0], params['sandbox_path'][0]
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', message_id) or not sandbox_path_valid(sandbox):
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


def observe_descriptor(path, method, status, raw, origin, book, seat, *, library=False):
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
        if (url.startswith('/') and not url.startswith('//')
                and EXECUTOR_FILE.fullmatch(target.path.removeprefix('/'))):
            target = urlsplit(urljoin(origin, url))
        if (target.scheme != source.scheme or target.netloc != source.netloc
                or target.username is not None or target.password is not None
                or target.fragment):
            return
        executor = EXECUTOR_FILE.fullmatch(target.path.removeprefix('/'))
        if executor:
            if executor[1] == route[1]:
                book.claim(executor_resource(target.path[1:], target.query), seat)
            return
        if library and not target.query:
            lib = library_file(target.path.removeprefix('/'))
            if lib:
                book.claim(lib, seat)
                return
        if target.path != '/backend-api/estuary/content':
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


_FILE_POINTER = re.compile(r'(?:sediment|file-service)://(file[-_][A-Za-z0-9_-]{1,123})')
_FILE_ID = re.compile(r'file[-_][A-Za-z0-9_-]{1,123}')
# A structured payload is bounded: history is upstream data, and this walk must
# not turn a pathological tree into unbounded CPU while a page waits for it.
_FILE_WALK_NODES = 2048
_FILE_WALK_DEPTH = 8


def _structured_file_ids(value):
    """File ids that are an entire structured field, never a substring of prose.

    A bare id is evidence only where the protocol puts resources: a content
    part object, an attachment, or metadata. Plain-text `parts` and `text` are
    the message's prose, so an id inside them (even a part that is exactly an
    id) stays unclaimed.
    """
    found, stack, nodes = [], [(value, 0)], 0
    while stack and nodes < _FILE_WALK_NODES:
        current, depth = stack.pop()
        nodes += 1
        if depth > _FILE_WALK_DEPTH:
            continue
        if isinstance(current, str):
            pointer = _FILE_POINTER.fullmatch(current)
            if pointer:
                found.append(pointer[1])
            elif _FILE_ID.fullmatch(current):
                found.append(current)
        elif isinstance(current, dict):
            for key, item in current.items():
                if key == 'text':
                    continue
                if key == 'parts' and isinstance(item, list):
                    # Text parts are the message's prose; only structured
                    # objects inside the list can carry a reference.
                    stack.extend((part, depth + 1) for part in item
                                 if not isinstance(part, str))
                elif isinstance(item, (dict, list, str)):
                    stack.append((item, depth + 1))
        elif isinstance(current, list):
            for item in current:
                if isinstance(item, (dict, list, str)):
                    stack.append((item, depth + 1))
    return found


def observe_file_message(book, seat, parent, message):
    """Claim generated, non-image files from a completed assistant/tool message.

    The conversation's owner is the only evidence needed: the message belongs
    to an owned conversation, the passenger did not author it, and the id is a
    whole structured field rather than text the model happened to write.
    First-writer wins in the ledger, so this can never take a file from a seat
    that already owns it.
    """
    if (seat is None or not isinstance(parent, str) or not book.owns(parent, seat)
            or not isinstance(message, dict)):
        return
    author = message.get('author')
    if not isinstance(author, dict) or author.get('role') not in ('assistant', 'tool'):
        return
    # `status` is omitted by some older payloads; when it is present it must
    # say the turn finished successfully.
    if message.get('status', 'finished_successfully') != 'finished_successfully':
        return
    for key in ('content', 'metadata', 'attachments'):
        value = message.get(key)
        if value is not None:
            for file_id in _structured_file_ids(value):
                book.claim(file_id, seat)


def observe_files_history(book, seat, history):
    """Claim structured generated files from completed history messages."""
    if not isinstance(history, dict):
        return
    parent = history.get('conversation_id')
    messages = history.get('messages')
    for message in messages if isinstance(messages, list) else []:
        observe_file_message(book, seat, parent, message)
    mapping = history.get('mapping')
    if isinstance(mapping, dict):
        for node in mapping.values():
            if isinstance(node, dict):
                observe_file_message(book, seat, parent, node.get('message'))


def _observe_live_file_card(book, seat, parent, message):
    if (seat is None or not isinstance(parent, str) or not book.owns(parent, seat)
            or not isinstance(message, dict) or message.get('status') != 'finished_successfully'):
        return
    author, content = message.get('author'), message.get('content')
    if (not isinstance(author, dict) or author.get('role') not in ('assistant', 'tool')
            or not isinstance(content, dict) or content.get('content_type') != 'multimodal_text'):
        return
    parts = content.get('parts')
    for part in parts if isinstance(parts, list) else ():
        if not isinstance(part, dict) or part.get('content_type') != 'file_asset_pointer':
            continue
        pointer = part.get('asset_pointer')
        if isinstance(pointer, str) and (match := _FILE_POINTER.fullmatch(pointer)):
            book.claim(match[1], seat)


async def observe_images_stream(source, book, seat):
    """Register typed image and file references before forwarding root envelopes.

    SSE patches/text are deliberately not interpreted as ownership. The observed
    current protocol sends structured cards as full root-add messages.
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
                root_add = event.get('p', '') == '' and event.get('o', 'add') == 'add'
                if ('message' not in event and isinstance(event.get('v'), dict)
                        and root_add):
                    event = event['v']
                parent, message = event.get('conversation_id'), event.get('message')
                observe_image_message(book, seat, parent, message, live=True)
                if root_add:
                    _observe_live_file_card(book, seat, parent, message)
            if dropping or len(pending) > limit:
                dropping = True
                # Longest incomplete separator is CR LF CR. Never interpret
                # the tail of an oversized event as a new trusted message.
                pending = pending[-3:]
        yield chunk


# A file-scoped expectation for native downloads/iframes without custom headers.
# It never replaces the session cookie or file-source authorization. Ported from
# the public-benefit mirror (generated_files.py); the commercial path leaves it
# unused unless `MIRROR_PUBLIC_BENEFIT=1`.
BINDING_PARAM = '__cs_file'
BINDING_TTL = 600

_LIBRARY = re.compile(
    r'backend-api/files/library/files/(libfile_[A-Za-z0-9_-]{1,128})/download_redirect')


def library_file(path):
    match = _LIBRARY.fullmatch(path)
    return match[1] if match else None


def file_resource(url, origin):
    from urllib.parse import urljoin
    try:
        target, source = urlsplit(urljoin(origin + '/', url)), urlsplit(origin)
        if (target.scheme, target.netloc) != (source.scheme, source.netloc):
            return None
        if target.username or target.password or target.fragment:
            return None
        lib = library_file(target.path.removeprefix('/'))
        query = parse_qs(target.query, keep_blank_values=True)
        if lib and not query:
            return 'generated-library:' + lib
        if target.path == '/backend-api/estuary/content':
            ids = query.get('id', [])
            if len(ids) == 1 and re.fullmatch(r'file[-_][A-Za-z0-9_-]{1,123}', ids[0]):
                return ids[0]
    except (ValueError, TypeError):
        pass
    return None


def bind_url(url, origin, key, who, now=None):
    import hashlib
    import hmac
    import time
    from urllib.parse import urljoin, urlunsplit

    from .tab_binding import binding
    if not file_resource(url, origin):
        return url
    target = urlsplit(urljoin(origin + '/', url))
    expires = int(time.time() if now is None else now) + BINDING_TTL
    message = json.dumps([binding(key, who), target.path, target.query, expires],
                         separators=(',', ':')).encode()
    tag = hmac.new(key, b'file-binding/v1:' + message, hashlib.sha256).hexdigest()
    query = target.query + ('&' if target.query else '') + BINDING_PARAM + '=' + str(expires) + '.' + tag
    return urlunsplit(target._replace(query=query))


def verify_binding(url, origin, value, key, who, now=None):
    import hmac
    import time
    try:
        expiry, signature = value.split('.', 1)
        expiry = int(expiry)
        at = time.time() if now is None else now
        if not 0 <= expiry - at <= BINDING_TTL:
            return False
        expected = bind_url(url, origin, key, who, now=expiry - BINDING_TTL)
        token = parse_qs(urlsplit(expected).query).get(BINDING_PARAM, [])
        return len(token) == 1 and hmac.compare_digest(token[0], value)
    except (ValueError, TypeError):
        return False
