"""Work execution policy for the proven HTTP conversation request shapes.

Only upstream evidence can classify models and existing conversations. Client
origin can deny Work, but cannot grant Chat. History reads remain available.
"""
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
import math
import time
from typing import Callable, Mapping
import asyncio
from utils.Logger import logger
from utils.antiban.circuit import parse_retry_after

from fastapi import HTTPException
from gateway.conversation_scope import (
    CONVERSATION_ID_PATTERN, alias_normalize, conversation_is_foreign,
)

CATALOG_TTL_SECONDS = 60
MAX_CATALOG_SCOPES = 256


@dataclass(frozen=True)
class Catalog:
    fetched_at: float
    models: dict[str, bool]


_catalogs: OrderedDict[str, Catalog] = OrderedDict()
_conversations = OrderedDict()
_conversation_reads = {}
_conversation_backoffs = OrderedDict()
CONVERSATION_TTL_SECONDS = 300
MAX_CONVERSATIONS = 4096
HISTORY_RETRY_SECONDS = 30


def _history_rate_limit(seconds):
    return HTTPException(429, "Conversation history is temporarily rate limited",
                         headers={"Retry-After": str(math.ceil(seconds))})


def _consume_read_result(task):
    # A disconnected caller leaves the shared, shielded read running. Observe
    # its failure even when every waiter has gone, without cancelling peers.
    if not task.cancelled():
        task.exception()


def _remember_chat(scope, conversation_id):
    if not isinstance(conversation_id, str) or not CONVERSATION_ID_PATTERN.fullmatch(conversation_id):
        return
    key = (scope, conversation_id)
    _conversations[key] = time.monotonic()
    _conversations.move_to_end(key)
    while len(_conversations) > MAX_CONVERSATIONS:
        _conversations.popitem(last=False)


def remember_history_chat(raw, cid, *, account, base_url, headers):
    """Use already-read upstream evidence instead of issuing a second detail GET."""
    try:
        detail = json.loads(raw)
    except (TypeError, ValueError):
        return
    if (isinstance(detail, dict) and detail.get('conversation_id') == cid
            and 'conversation_origin' in detail and detail['conversation_origin'] in (None, 'chat')):
        _remember_chat(_scope(account, base_url, headers), cid)


def _unique_fields(items):
    parsed = {}
    for key, value in items:
        if key in parsed:
            raise ValueError("ambiguous generation payload")
        parsed[key] = value
    return parsed


def conversation_payload(raw: bytes) -> dict:
    try:
        body = json.loads(raw, object_pairs_hook=_unique_fields)
    except (ValueError, TypeError):
        raise HTTPException(400, "protocol_unsupported: invalid conversation payload") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "protocol_unsupported: invalid conversation payload")
    if body.get("conversation_origin") == "tpp":
        raise HTTPException(403, "Work is unavailable; please use Chat")
    return body



def enforce_work_path(path: str) -> None:
    if alias_normalize(path).rstrip("/") == "backend-api/tpp/work-handoff/convert":
        raise HTTPException(403, "Work is unavailable; please use Chat")


def enforce_conversation_owner(body: dict, seed: str) -> None:
    conversation_id = body.get("conversation_id")
    if conversation_id is None:
        return
    if (not isinstance(conversation_id, str)
            or not CONVERSATION_ID_PATTERN.fullmatch(conversation_id)):
        raise HTTPException(422, "protocol_unsupported: invalid conversation identifier")
    if conversation_is_foreign(conversation_id, seed):
        raise HTTPException(404, "Conversation not found")


async def _enforce_existing_conversation(body, *, account, base_url, headers, cookies, fp, client_type):
    cid = body.get('conversation_id')
    if cid is None:
        return
    scope = _scope(account, base_url, headers)
    key = (scope, cid) if isinstance(cid, str) else None
    stamp = _conversations.get(key)
    if stamp is not None and time.monotonic() - stamp < CONVERSATION_TTL_SECONDS:
        return
    if key is None:
        raise HTTPException(422, 'protocol_unsupported: invalid conversation identifier')
    retry_at = _conversation_backoffs.get(key)
    if retry_at is not None:
        remaining = retry_at - time.monotonic()
        if remaining > 0:
            _conversation_backoffs.move_to_end(key)
            raise _history_rate_limit(remaining)
        del _conversation_backoffs[key]
    # Preparing and sending the same turn must not issue parallel history GETs.
    task = _conversation_reads.get(key)
    if task is None:
        async def read():
            try:
                await _read_existing_conversation(body, account=account, base_url=base_url,
                    headers=headers, cookies=cookies, fp=fp, client_type=client_type)
                _remember_chat(scope, cid)
            except HTTPException as exc:
                if exc.status_code == 429:
                    _conversation_backoffs[key] = time.monotonic() + int(exc.headers['Retry-After'])
                    _conversation_backoffs.move_to_end(key)
                    while len(_conversation_backoffs) > MAX_CONVERSATIONS:
                        _conversation_backoffs.popitem(last=False)
                raise
            finally:
                _conversation_reads.pop(key, None)
        task = asyncio.create_task(read())
        _conversation_reads[key] = task
        task.add_done_callback(_consume_read_result)
    await asyncio.shield(task)


async def _read_existing_conversation(body, *, account, base_url, headers, cookies, fp, client_type):
    conversation_id = body.get("conversation_id")
    if conversation_id is None:
        return
    # Keep path construction safe even when a caller invokes the policy directly.
    if (not isinstance(conversation_id, str)
            or not CONVERSATION_ID_PATTERN.fullmatch(conversation_id)):
        raise HTTPException(422, "protocol_unsupported: invalid conversation identifier")
    proxy = fp.get("proxy_url")
    if proxy:
        proxy = proxy.replace("{}", hashlib.md5(account.encode()).hexdigest())
    client = client_type(proxy=proxy, impersonate=fp.get("impersonate", "safari15_3"), timeout=15)
    try:
        response = await client.get(
            f"{base_url.rstrip('/')}/backend-api/conversation/{conversation_id}",
            headers={**headers, "Cache-Control": "no-cache, no-store", "Pragma": "no-cache"},
            cookies=cookies, allow_redirects=False)
        if response.status_code != 200:
            logger.warning(f'[work_policy] conversation_read status={response.status_code}')
            if response.status_code == 429:
                delay = parse_retry_after(getattr(response, 'headers', None)) or HISTORY_RETRY_SECONDS
                raise _history_rate_limit(delay)
            raise ValueError("conversation unavailable")
        detail = response.json()
        if (not isinstance(detail, dict) or detail.get("conversation_id") != conversation_id
                or "conversation_origin" not in detail):
            raise ValueError("conversation unclassified")
        origin = detail["conversation_origin"]
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "protocol_unsupported: conversation cannot be classified") from None
    finally:
        await client.close()
    if origin == "tpp":
        raise HTTPException(403, "Work is unavailable; please use Chat")
    if origin is not None and origin != "chat":
        raise HTTPException(422, "protocol_unsupported: conversation cannot be classified")


def is_generation_path(path: str) -> bool:
    normalized = path.lstrip("/").replace("backend-alt/", "backend-api/", 1)
    return normalized in ("backend-api/conversation", "backend-api/f/conversation")


def _scope(account: str, base_url: str, headers: Mapping[str, str]) -> str:
    workspace = next((value for name, value in headers.items()
                      if name.lower() == "chatgpt-account-id"), "")
    # Credential rotation does not change the proven account/workspace.
    from utils.antiban import state
    return hashlib.sha256(json.dumps([state.key(account), base_url, workspace]).encode()).hexdigest()


def _parse_catalog(payload) -> dict[str, bool]:
    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
        raise ValueError("invalid catalog")
    models = {}
    for item in payload["models"]:
        if not isinstance(item, dict):
            continue
        slug, work = item.get("slug"), item.get("is_work_mode_model")
        if isinstance(slug, str) and slug and type(work) is bool:
            # An ambiguous duplicate must never turn an explicit Work into Chat.
            models[slug] = models.get(slug, False) or work
    return models


async def enforce_work_policy(body: dict, *, account: str, base_url: str,
                              headers: Mapping[str, str], cookies: dict,
                              fp: dict, client_type) -> Callable[[str], None]:
    """Classify before trial reservation, sentinel exchange, or generation writes.

    A missing model is also unknown: choosing an upstream default is not proof
    that it is a Chat model. Cached unknowns get a fresh catalog read once.
    """
    if body.get("conversation_origin") == "tpp":
        raise HTTPException(403, "Work is unavailable; please use Chat")
    model = body.get("model")
    if not isinstance(model, str) or not model:
        raise HTTPException(422, "protocol_unsupported: model cannot be classified")
    await _enforce_existing_conversation(
        body, account=account, base_url=base_url, headers=headers,
        cookies=cookies, fp=fp, client_type=client_type)
    key = _scope(account, base_url, headers)
    catalog = _catalogs.get(key)
    if catalog is None or time.monotonic() - catalog.fetched_at >= CATALOG_TTL_SECONDS or model not in catalog.models:
        proxy = fp.get("proxy_url")
        if proxy:
            proxy = proxy.replace("{}", hashlib.md5(account.encode()).hexdigest())
        client = client_type(proxy=proxy, impersonate=fp.get("impersonate", "safari15_3"), timeout=15)
        try:
            response = await client.get(f"{base_url}/backend-api/models", headers=dict(headers),
                                        cookies=cookies, allow_redirects=False)
            if response.status_code != 200:
                raise ValueError("catalog unavailable")
            catalog = Catalog(time.monotonic(), _parse_catalog(response.json()))
        except Exception:
            raise HTTPException(503, "protocol_unsupported: model catalog unavailable") from None
        finally:
            await client.close()
        _catalogs[key] = catalog
        _catalogs.move_to_end(key)
        while len(_catalogs) > MAX_CATALOG_SCOPES:
            _catalogs.popitem(last=False)
    else:
        _catalogs.move_to_end(key)
    work = catalog.models.get(model)
    if work is None:
        raise HTTPException(422, "protocol_unsupported: model cannot be classified")
    if work:
        raise HTTPException(403, "Work is unavailable; please use Chat")
    # This proof is issued only after both origin and model pass. Feed it only
    # IDs in the successful upstream generation stream, never client input or
    # history/status reads. It is classification metadata, not cached messages.
    return lambda cid: _remember_chat(key, cid)
