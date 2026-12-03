"""Private, completed Chat snapshots; never cache polling or active research.

Authorization and ownership checks run before read(). Raw JSON is rewritten for
this request after read(), so host rewriting and resource/socket registration
run for every delivery. No content is written to disk.
"""
import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from functools import wraps
import math
import time

from starlette.responses import Response

from gateway.conversation_scope import (
    CONVERSATION_ID_PATTERN, alias_normalize, body_conversation_id, path_conversation_ids,
)
from utils.antiban.circuit import parse_retry_after

TTL = 300
MAX_ENTRIES = 256
MAX_BYTES = 32 * 1024 * 1024
MAX_ENTRY_BYTES = 4 * 1024 * 1024
# Suppress duplicate reads of this endpoint, not a different detail API.
FALLBACK_COOLDOWN = 5
_cache = OrderedDict()
_cooldowns = OrderedDict()
_inflight = {}
_active = {}
_epoch = 0


@dataclass(frozen=True)
class Key:
    owner: str
    account: str
    base: str
    path: str
    query: tuple
    generation: int
    conversation_id: str

    @property
    def cooldown(self):
        return (self.owner, self.account, self.base, self.generation, self.conversation_id, self.path)


@dataclass(frozen=True)
class Result:
    status: int
    content: str
    headers: dict


def _retry_after(result):
    if result.status != 429:
        return result
    delay = parse_retry_after(result.headers) or FALLBACK_COOLDOWN
    headers = {k: v for k, v in result.headers.items() if k.lower() != 'retry-after'}
    return Result(result.status, result.content, {**headers, 'retry-after': str(delay)})


def read_key(method, *, owner, account, base, path, query, generation=0):
    path = alias_normalize(path).rstrip('/')
    parts = path.split('/')
    if (method != 'GET' or not owner or len(parts) != 3
            or parts[:2] not in (['backend-api', 'conversation'], ['backend-api', 'conversations'])
            or not CONVERSATION_ID_PATTERN.fullmatch(parts[2])):
        return None
    return Key(owner, account, base, path, tuple(query), generation, parts[2])


def completed(payload, cid):
    if (not isinstance(payload, dict) or payload.get('conversation_id') != cid
            or 'conversation_origin' not in payload or payload['conversation_origin'] not in (None, 'chat')
            or 'async_status' not in payload or payload['async_status'] is not None):
        return False
    node = payload.get('current_node')
    if not isinstance(node, str):
        return False
    messages = payload.get('messages')
    if isinstance(messages, list):
        message = next((m for m in messages if isinstance(m, dict) and m.get('id') == node), None)
    else:
        mapping = payload.get('mapping')
        item = mapping.get(node) if isinstance(mapping, dict) else None
        message = item.get('message') if isinstance(item, dict) else None
    return (isinstance(message, dict) and message.get('status') == 'finished_successfully'
            and message.get('end_turn') is True
            and isinstance(message.get('author'), dict) and message['author'].get('role') == 'assistant'
            and message.get('recipient') == 'all' and message.get('channel') in (None, 'final')
            and isinstance(message.get('content'), dict) and message['content'].get('content_type') == 'text')


def _invalidate(owner, cid=None):
    global _epoch
    _epoch += 1
    for key in list(_cache):
        if key.owner == owner and (cid is None or key.conversation_id == cid):
            _cache.pop(key, None)


def begin_mutation(owner, cid=None):
    _invalidate(owner, cid)
    scope = (owner, cid)
    _active[scope] = _active.get(scope, 0) + 1
    done = False
    def end():
        nonlocal done
        if done:
            return
        done = True
        _invalidate(owner, cid)
        count = _active.get(scope, 1) - 1
        if count:
            _active[scope] = count
        else:
            _active.pop(scope, None)
    return end


def _busy(key):
    return (key.owner, None) in _active or (key.owner, key.conversation_id) in _active


async def read(key, loader):
    now = time.monotonic()
    for expired in [k for k, (until, _) in _cache.items() if until <= now]:
        _cache.pop(expired, None)
    cached = _cache.get(key) if not _busy(key) else None
    if cached:
        _cache.move_to_end(key)
        return cached[1], 'hit'
    for expired in [k for k, (until, _) in _cooldowns.items() if until <= now]:
        _cooldowns.pop(expired, None)
    cooldown = _cooldowns.get(key.cooldown)
    if cooldown:
        until, result = cooldown
        return Result(result.status, result.content,
                      {**result.headers, 'retry-after': str(max(1, math.ceil(until - now)))}), 'cooldown'
    flight = (asyncio.get_running_loop(), key, _epoch)
    task = _inflight.get(flight)
    shared = task is not None
    if task is None:
        if len(_inflight) >= MAX_ENTRIES:
            return _retry_after(await loader()), 'miss'
        epoch = _epoch
        async def load():
            import json
            result = _retry_after(await loader())
            size = len(result.content) * 4
            if result.status == 429 and size <= 16 * 1024:
                delay = int(result.headers['retry-after'])
                _cooldowns[key.cooldown] = (time.monotonic() + delay, result)
                while len(_cooldowns) > MAX_ENTRIES:
                    _cooldowns.popitem(last=False)
            if result.status == 200 and epoch == _epoch and not _busy(key):
                try:
                    valid = completed(json.loads(result.content), key.conversation_id)
                except (ValueError, TypeError):
                    valid = False
                if valid and size <= MAX_ENTRY_BYTES:
                    _cache[key] = (time.monotonic() + TTL, result)
                    while _cache and (len(_cache) > MAX_ENTRIES or
                            sum(len(v[1].content) * 4 for v in _cache.values()) > MAX_BYTES):
                        _cache.popitem(last=False)
            return result
        task = asyncio.create_task(load())
        _inflight[flight] = task
        def finished(done):
            _inflight.pop(flight, None)
            if not done.cancelled():
                done.exception()
        task.add_done_callback(finished)
    return await asyncio.shield(task), 'coalesced' if shared else 'miss'


class _MutationResponse(Response):
    def __init__(self, response, end):
        super().__init__(content=getattr(response, 'body', b''), status_code=response.status_code)
        self.raw_headers = response.raw_headers
        self.response, self.end = response, end

    async def __call__(self, scope, receive, send):
        try:
            await self.response(scope, receive, send)
        finally:
            self.end()


def invalidate_mutations(handler):
    """Invalidate before writes and after the entire generation stream, even on abort."""
    @wraps(handler)
    async def wrapped(request, *args, **kwargs):
        from gateway.chat_access import browser_owner
        path = alias_normalize(request.url.path)
        mutation = request.method in ('POST', 'PATCH', 'PUT', 'DELETE') and (
            path in ('backend-api/conversation', 'backend-api/f/conversation', 'backend-api/conversations')
            or path.startswith(('backend-api/conversation/', 'backend-api/conversations/'))
        ) and path != 'backend-api/conversation/init'
        owner = browser_owner(request) if mutation else ''
        cid = None
        if owner:
            ids = path_conversation_ids(path)
            cid = ids[0] if len(ids) == 1 else None
            if path in ('backend-api/conversation', 'backend-api/f/conversation') and request.method == 'POST':
                cid = body_conversation_id(await request.body())
                # A new chat cannot change any previously cached conversation.
                if not cid:
                    owner = ''
        end = begin_mutation(owner, cid) if owner else None
        try:
            response = await handler(request, *args, **kwargs)
        except BaseException:
            if end:
                end()
            raise
        if end and hasattr(response, 'body_iterator'):
            return _MutationResponse(response, end)
        if end and hasattr(response, 'response'):
            return _MutationResponse(response, end)
        if end:
            end()
        return response
    return wrapped
