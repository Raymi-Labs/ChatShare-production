"""Chat request-family protection. Errors are facts, never user-content guesses."""
from contextlib import closing
import json
import math
import time
from utils import configs
from utils.antiban import state

FAMILIES = frozenset({'chat', 'research', 'image', 'upload', 'history', 'history_paginated', 'download', 'personal', 'metadata', 'research_poll', 'research_control'})
MANUAL = frozenset({'cf_challenge', 'turnstile_required', 'arkose_required', 'account_deactivated'})
CODES = frozenset({
    'rate_limited', 'rate_limit_exceeded', 'too_many_requests', 'chat_limit', 'message_cap',
    'research_limit', 'deep_research_limit', 'image_generation_limit', 'upload_limit',
    'file_storage_limit', 'account_deactivated', 'account_unavailable', 'invalid_grant',
    'token_expired', 'unauthorized', 'turnstile_required', 'arkose_required',
})
_ephemeral = {}


def error_code(detail):
    if isinstance(detail, (bytes, str)):
        try:
            detail = json.loads(detail)
        except (ValueError, TypeError):
            # Internal callers may already have reduced structured evidence.
            return detail if isinstance(detail, str) and detail in CODES else ''
    if not isinstance(detail, dict):
        return ''
    error = detail.get('error', detail)
    if isinstance(error, str):
        return error if error in CODES else ''
    if isinstance(error, dict):
        code = error.get('code') or error.get('type')
        return code if isinstance(code, str) and code in CODES else ''
    return ''


def family(path='', body=None):
    path = path.lower()
    if 'files' in path or 'upload' in path:
        return 'download' if any(x in path for x in ('download', 'content')) else 'upload'
    if any(x in path for x in ('research', 'deep-research')):
        return 'research'
    if any(x in path for x in ('image', 'estuary')):
        return 'image'
    if any(x in path for x in ('settings', 'connector', 'project', 'memory')):
        return 'personal'
    if body:
        from gateway.research_progress import is_research_turn
        if is_research_turn(body):
            return 'research'
        if isinstance(body, dict) and 'image_gen' in json.dumps(body.get('system_hints', [])):
            return 'image'
    return 'chat'


def request_family(path, method, body=None, *, research=False):
    from gateway.conversation_scope import alias_normalize, CONVERSATION_ID_PATTERN
    normalized = alias_normalize(path).rstrip('/')
    parts = normalized.split('/')
    if (method == 'GET' and len(parts) == 3 and parts[:2] == ['backend-api', 'conversations']
            and CONVERSATION_ID_PATTERN.fullmatch(parts[2])):
        return 'history_paginated'
    if method == 'GET' and 'conversation' in normalized:
        return 'history'
    if research and method == 'POST':
        name = (body or {}).get('params', {}).get('name')
        if name == 'export':
            return 'download'
        return 'research_poll' if name in ('get_state', 'subscribe') else 'research_control'
    selected = family(normalized, body)
    return 'metadata' if selected == 'chat' else selected


def snapshot(token):
    identity = state.key(token)
    return state.read(identity, 'features') if identity.startswith('protection:') else dict(_ephemeral.get(identity, {}))


def _save(token, value):
    identity = state.key(token)
    if identity.startswith('protection:'):
        state.write(identity, 'features', value)
    else:
        _ephemeral[identity] = value


def remaining(token, feature):
    saved = snapshot(token)
    if saved.get('manual_reason'):
        return 3600  # Manual states never disappear merely because time passed.
    now = time.time()
    until = max(saved.get('account', {}).get('until', 0), saved.get(feature, {}).get('until', 0))
    return max(0, math.ceil(until - now))


def recover(token):
    """Called only after a fresh authenticated fleet probe, not a page load."""
    saved = snapshot(token)
    saved.pop('manual_reason', None)
    saved.pop('account', None)
    _save(token, saved)


def report(token, feature, status, detail=None, headers=None):
    if not configs.enable_antiban:
        return False
    from utils.antiban.circuit import parse_retry_after
    headers = {str(k).lower(): str(v).lower() for k, v in (headers or {}).items()}
    code = error_code(detail)
    if headers.get('cf-mitigated') == 'challenge':
        code = 'cf_challenge'
    saved = snapshot(token)
    if code in MANUAL and (status >= 400 or code == 'cf_challenge'):
        saved['manual_reason'] = code
        _save(token, saved)
        return True
    if status == 401:
        from utils.credential_maintenance import request_access_repair
        request_access_repair(token)
        # Existing credential maintenance owns refresh and its durable failure
        # states. Do not conflate a refreshable AT with account rate pressure.
        return False
    if status != 429 and code not in {'research_limit', 'deep_research_limit', 'image_generation_limit', 'upload_limit', 'file_storage_limit'}:
        return False
    feature = {'research_limit': 'research', 'deep_research_limit': 'research',
               'image_generation_limit': 'image', 'upload_limit': 'upload',
               'file_storage_limit': 'upload'}.get(code, feature)
    if feature not in FAMILIES:
        feature = 'chat'
    previous = saved.get(feature, {})
    level = min(int(previous.get('level', 0)), 3)
    delay = max(parse_retry_after(headers), min(30 * 2 ** level, 300))
    saved[feature] = {'until': max(previous.get('until', 0), time.time() + delay),
                      'level': min(level + 1, 3), 'reason': code or 'rate_limited'}
    _save(token, saved)
    return True


def background_research(token, active_ids=(), *, conn=None):
    """Execution continues after SSE closes; use the existing durable ledgers."""
    from utils import store
    if conn is None:
        with closing(store._connect()) as connection:
            return background_research(token, active_ids, conn=connection)
    siblings = store.sibling_account_tokens(conn, token)
    ids = [r[0] for r in conn.execute('SELECT account_id FROM accounts WHERE token IN (' +
           ','.join('?' for _ in siblings) + ')', siblings)]
    if not ids:
        return 0
    marks = ','.join('?' for _ in ids)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    found = set()
    if 'usage_details' in tables:
        found.update(r[0] for r in conn.execute(
            "SELECT request_id FROM usage_details WHERE account_id IN (" + marks +
            ") AND generation_kind='research' AND outcome='processing' AND upstream_task_id IS NOT NULL", ids))
    if 'experience_tasks' in tables:
        found.update(r[0] for r in conn.execute(
            "SELECT attempt_id FROM experience_tasks WHERE account_id IN (" + marks +
            ") AND kind='research' AND submission_count=1 AND upstream_completed_at IS NULL "
            "AND phase NOT IN ('failed','delivery_expired')", ids))
    return len(found - set(active_ids))


def claim_submission(token, owner, payload):
    """An identical research Start is never POSTed twice, even after restart.

    Only an official message ID supplies an idempotency key; no content hashing
    that could mistake an intentional repeated question for a duplicate.
    """
    import hashlib
    from utils import store
    messages = payload.get('messages') or []
    ids = [m.get('id') for m in messages if isinstance(m, dict) and m.get('id')]
    if not ids or family(body=payload) != 'research':
        return True
    raw = json.dumps([state.key(token), owner, payload.get('conversation_id'),
                      payload.get('parent_message_id'), payload.get('action'), ids], sort_keys=True)
    name = 'antiban.submission.' + hashlib.sha256(raw.encode()).hexdigest()
    return store.compare_and_set_meta(name, None, str(int(time.time())))


def describe(token, *, conn=None):
    from utils.antiban import concurrency
    saved = snapshot(token)
    labels = {'chat': '聊天', 'research': '深度研究', 'image': '生图', 'upload': '上传',
              'history': '历史记录', 'history_paginated': '分页历史详情', 'download': '下载', 'personal': '个人空间', 'metadata': '页面准备', 'research_poll': '研究进度', 'research_control': '研究操作', 'account': '整个账号'}
    reasons = {'cf_challenge': '上游要求人机验证', 'turnstile_required': '上游要求人机验证',
               'arkose_required': '上游要求人机验证', 'account_deactivated': '上游账号已停用'}
    manual = saved.get('manual_reason', '')
    restrictions = [{'feature': k, 'label': labels[k], 'until': v['until'],
                     'seconds': max(0, math.ceil(v['until'] - time.time())),
                     'reason': '文件存储已满' if v.get('reason') == 'file_storage_limit' else '上游暂时限额'}
                    for k, v in saved.items() if k in labels and isinstance(v, dict) and v.get('until', 0) > time.time()]
    return {'manual': bool(manual), 'reason': reasons.get(manual, ''), 'restrictions': restrictions,
            'in_flight': concurrency.in_flight(token),
            'research': background_research(token, concurrency.active_executions, conn=conn),
            'limit': None,
            'action': '完成官方验证或更新凭据后，点击检测全部账号' if manual else '系统自动恢复，无需换号'}


def claim_control(task, body):
    """The observed Start control is skip_sleep, separate from generation POST."""
    import hashlib
    from fastapi import HTTPException
    from utils import store
    if (not configs.enable_antiban or not task or body.get('method') != 'tools/call'
            or (body.get('params') or {}).get('name') != 'skip_sleep'):
        return None, None
    identity = [task.account_id, task.conversation_id, task.tool_message_id, task.upstream_task_id]
    name = 'antiban.control.' + hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    if store.compare_and_set_meta(name, None, '{"state":"submitting"}'):
        return name, None
    existing = json.loads(store.get_meta(name, strict=True) or '{}')
    if existing.get('state') == 'complete':
        return name, existing
    raise HTTPException(409, 'Research Start is already submitted; check the original research progress')


def complete_control(name, status, content):
    """Retain the successful control reply, never another upstream submission.

    This small private reply shares the task database's trust boundary. It is
    not exposed in operator metrics; socket capabilities are rewritten on read.
    """
    from utils import store
    if name and 200 <= status < 300 and len(content.encode()) <= 65536:
        try:
            parsed = json.loads(content)
        except (TypeError, ValueError):
            return
        if not isinstance(parsed, dict) or parsed.get('isError') is True or parsed.get('error'):
            return
        store.compare_and_set_meta(name, '{"state":"submitting"}',
            json.dumps({'state': 'complete', 'status': status, 'content': content}))


_probes = {}


def claim_probe(token, feature):
    """Only one request tests recovery of an expired feature cooldown."""
    saved = snapshot(token)
    wait = remaining(token, feature)
    if wait:
        return wait, None
    if feature not in saved:
        return 0, None
    identity = (state.key(token), feature)
    if identity in _probes:
        return 1, None
    owner = object()
    _probes[identity] = owner
    return 0, owner


def release_probe(token, feature, owner):
    identity = (state.key(token), feature)
    if owner is not None and _probes.get(identity) is owner:
        _probes.pop(identity, None)


def success(token, feature, owner):
    identity = (state.key(token), feature)
    if owner is None or _probes.get(identity) is not owner:
        return
    saved = snapshot(token)
    if saved.get(feature, {}).get('until', 0) <= time.time():
        saved.pop(feature, None)
        _save(token, saved)
    release_probe(token, feature, owner)
