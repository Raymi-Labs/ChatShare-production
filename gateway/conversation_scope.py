"""Which Seed a conversation belongs to.

A mirror account is shared: one upstream account can be bound to several Seeds,
so a conversation id is only meaningful together with the Seed that created it.
Both the explicit generation routes and the catch-all proxy need that answer,
and they must not disagree -- so it lives here rather than in either of them.

Deliberately import-light: ``gateway/backend.py`` registers a catch-all route at
import time, so importing it from ``gateway/f_conversation_gateway.py`` would
register that catch-all *before* the f/conversation route and silently route real
turns through the generic proxy (measured: the turn still answered 200, but none
of the route's own behaviour ran).  This module registers no routes.
"""

import hashlib
import json
import re

import utils.globals as globals
from utils.Logger import logger

# A conversation id is a UUID.  The mirror must recognise one by its *shape*,
# never by its position in the path: the official frontend reaches a
# conversation through at least three shapes, and the alias family adds more.
#
# Measured on one real browser session against a live account (L1 app.log,
# 2026-09-14), the paths that actually arrived were:
#
#   48  /backend-api/conversations?offset=0&limit=28&order=updated&...
#   25  /backend-api/conversation/experimental/generate_autocompletions
#   12  /backend-api/conversation/<id>/textdocs
#   12  /backend-api/conversation/<id>/stream_status
#   10  /backend-api/conversations/<id>?include_has_versions=true&num_turns=10
#    4  /backend-api/conversation/id/<id>
#
# The positional rule this replaces (`conversation/([^/]+)`) read the segment
# after `conversation/` as the id.  That made `id` and `experimental` look like
# conversation ids, so 29 requests per session -- the delete entrypoint and the
# whole autocomplete feature -- were 404'd by our own gate, while the plural
# `conversations/<id>` shape failed to match at all and was forwarded upstream.
# One rule, wrong in both directions.
CONVERSATION_ID_PATTERN = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

# `backend-alt/*` is the same set of upstream endpoints under a second name.
# `gateway/reverseProxy.py` already normalises the alias for its scrub policy;
# the gate has to do the same, or every ban and every ownership check can be
# side-stepped by spelling the prefix differently.
_ALIAS_PREFIXES = ("backend-alt/", "backend-api/")


def path_conversation_ids(path: str) -> list:
    """Every UUID-shaped segment in the path, in order.

    Shape, not position (see CONVERSATION_ID_PATTERN).  Returning *all* of them
    matters: a path can carry more than one, and checking only the first would
    leave the rest unguarded.
    """
    return CONVERSATION_ID_PATTERN.findall(path or "")


def alias_normalize(path: str) -> str:
    """``backend-alt/...`` -> ``backend-api/...``; anything else unchanged.

    Both spellings reach the same upstream endpoints, so every path-literal
    rule (the ban table, the collection rule) must be applied to the normalised
    form.  Keeping the original around as well lets a rule name one spelling
    deliberately when that is what it means.
    """
    remainder = (path or "").lstrip("/")
    if remainder.startswith(_ALIAS_PREFIXES[0]):
        return _ALIAS_PREFIXES[1] + remainder[len(_ALIAS_PREFIXES[0]):]
    return remainder


def body_conversation_id(raw) -> str:
    """Conversation id from a request body, or '' when there is none to check.

    A first turn legitimately carries no id, or null: the id only appears once
    the upstream stream starts.  Those must not be treated as a failed lookup.
    """
    try:
        payload = json.loads(raw) if raw else None
    except Exception:
        return ""
    if not isinstance(payload, dict):
        return ""
    conversation_id = payload.get("conversation_id")
    return conversation_id if isinstance(conversation_id, str) else ""


def conversation_owner(conversation_id: str) -> str:
    """Which Seed the mirror has recorded for a conversation, '' if nobody.

    Reads the same in-memory view the conversation detail route checks, so the
    two decisions cannot disagree.  A conversation the mirror has never seen
    returns '' and is *allowed*: refusing it would break every first turn and
    every conversation that predates the mirror's history.

    The scan is over ``seed_map``.  If the fleet grows enough for that to matter,
    the right fix is an indexed ``conv_id -> seed`` lookup on the conversations
    table in ``utils/store.py``, not a cache here.
    """
    if not isinstance(conversation_id, str):
        return ""
    conversation_id = conversation_id.strip()
    if not conversation_id:
        return ""
    from utils import store
    from gateway.chat_access import current
    if current():
        with store._connect() as conn:
            row = conn.execute('SELECT seed FROM conversations WHERE conv_id=?',
                               (conversation_id,)).fetchone()
        if row:
            return row[0]
    for seed, entry in globals.seed_map.items():
        if not isinstance(entry, dict):
            continue
        conversations = entry.get("conversations", [])
        if isinstance(conversations, str):
            conversations = [conversations]
        if not isinstance(conversations, (list, tuple, set)):
            continue
        if conversation_id in conversations:
            return seed
    return ""


def conversation_is_foreign(conversation_id: str, requester: str) -> bool:
    """Whether a conversation the mirror knows belongs to a different Seed."""
    owner = conversation_owner(conversation_id)
    return bool(owner) and owner != requester


def _anon(value) -> str:
    """不可逆标识摘要：可关联，不可反推。

    与 ``gateway/ws_relay.py`` 的 ``_anon`` 是同一套做法（sha256 前 8 位）——
    不另立第二套方案，日志里读到的摘要与那条链路对得上。seed 与会话 id 都是
    凭据形状的值，原值一律不入日志（``utils/log_buffer`` 会把日志副本送进管理后台）。
    """
    return hashlib.sha256(str(value).encode()).hexdigest()[:8] if value else "-"


def coarse_path(path: str) -> str:
    """日志用的粗粒度路径：去掉首尾斜杠后的前两段。

    会话 id 一类的标识不进日志，而「是哪个端点拒绝的」必须留下。与
    ``gateway/reverseProxy.py`` 的 ``_coarse_path`` 同一取舍（同一条日志线上
    两处给出的路径形状必须一致）。
    """
    return "/".join(str(path or "").strip("/").split("/")[:2])


def log_denied(gate: str, *, requester: str, conversation_id: str, path: str) -> None:
    """拒绝一次会话归属访问时留下的唯一记录点。

    为什么需要：拒绝的表现是浏览器收到一个 404，界面上看上去就是「按钮坏了」，
    而我们这一侧**一行都没有** —— 状态码只在 uvicorn 的访问日志里，谁都不回答
    「是哪一道闸拒的、按什么判据拒的」。2026-09-14 那次会话删除 404 就是这样从
    一个两分钟的判定变成几个小时的排查。

    ``gate`` 由调用点给出，取值就是那几道闸自己的名字；这条记录与做判定的代码
    出自同一处，不在别的地方再手写一遍「有哪些拒绝理由」。
    """
    logger.warning(f"[conversation_gate] phase=denied gate={gate} "
                   f"requester={_anon(requester)} conversation={_anon(conversation_id)} "
                   f"path={coarse_path(path)}")
