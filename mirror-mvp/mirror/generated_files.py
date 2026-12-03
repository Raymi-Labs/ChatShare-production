"""Attribute generated downloads using an already-authorized conversation.

A signed storage URL is not a seat grant. Only the successful interpreter
response may introduce its file id; the storage route keeps its ownership guard.
"""
import json
import re
from urllib.parse import parse_qs, urlsplit


_ROUTE = re.compile(r'backend-api/conversation/([A-Za-z0-9_-]{1,128})/interpreter/download')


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


def observe_image_message(book, seat, parent, message):
    """Only structural tool output of an owned conversation creates images.

    User text/attachments and arbitrary file-like strings are not evidence.
    First-writer ownership in the bound ledger prevents stealing existing files.
    """
    if (seat is None or not isinstance(parent, str) or not book.owns(parent, seat)
            or not isinstance(message, dict)
            or not isinstance(message.get('author'), dict)
            or message['author'].get('role') != 'tool'
            or message.get('status') != 'finished_successfully'):
        return
    content = message.get('content')
    if not isinstance(content, dict) or content.get('content_type') != 'multimodal_text':
        return
    parts = content.get('parts')
    for part in parts if isinstance(parts, list) else []:
        if not isinstance(part, dict) or part.get('content_type') != 'image_asset_pointer':
            continue
        pointer = part.get('asset_pointer')
        if not isinstance(pointer, str):
            continue
        match = re.fullmatch(r'(?:sediment|file-service)://(file[-_][A-Za-z0-9_-]{1,123})', pointer)
        if match:
            book.claim(match[1], seat)


def observe_images_history(book, seat, history):
    if not isinstance(history, dict):
        return
    parent = history.get('conversation_id')
    mapping = history.get('mapping')
    if isinstance(mapping, dict):
        for node in mapping.values():
            if isinstance(node, dict):
                observe_image_message(book, seat, parent, node.get('message'))


async def observe_images_stream(source, book, seat):
    """Observe complete root messages before forwarding their image references.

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
                observe_image_message(book, seat, event.get('conversation_id'), event.get('message'))
            if dropping or len(pending) > limit:
                dropping = True
                # Longest incomplete separator is CR LF CR. Never interpret
                # the tail of an oversized event as a new trusted message.
                pending = pending[-3:]
        yield chunk
