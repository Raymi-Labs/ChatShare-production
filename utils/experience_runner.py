"""Bounded recovery of original trial and paid executions; never generates.

Only the observed original-parent SDK widget_state carries a completed report.
The async session is an execution identity, not a conversation to fetch.
"""
import asyncio
import hashlib
import json
import time
from itertools import zip_longest

from fastapi import HTTPException
from fastapi.responses import Response

from chatgpt.authorization import verify_token
from chatgpt.fp import extract_header_fp, get_fp
from gateway.frontend_sync import (
    FrontendSessionError, current_frontend_request, get_session_cookie, refresh_cached_frontend,
)
from utils import experience_tasks as tasks, store, usage_details
from utils.Client import Client
from utils.configs import pick_chatgpt_base_url
from utils.Logger import logger

RESOURCE = 'connector_openai_deep_research'
RESOURCE_URIS = ('/' + RESOURCE + '/start', 'connectors://' + RESOURCE)


def _object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return {}
    return value if isinstance(value, dict) else {}


def research_message(message):
    """Recognize the observed trusted tool start, requiring matching session IDs."""
    message = _object(message)
    metadata = _object(message.get('metadata'))
    sdk = _object(metadata.get('chatgpt_sdk'))
    # Modern starts carry an authoritative resource URI; the SDK name is only a
    # display label. Fall back to the observed legacy name only without that
    # resource field, never to override an unrelated or malformed resource.
    resource_matches = (
        _object(metadata['invoked_resource']).get('resource_uri') in RESOURCE_URIS
        if 'invoked_resource' in metadata else sdk.get('resource_name') == RESOURCE)
    meta = _object(sdk.get('tool_response_metadata'))
    session = meta.get('async_task_conversation_id')
    content_session = _object(_object(message.get('content')).get('text')).get('session_id')
    if (_object(message.get('author')).get('role') != 'tool'
            or not resource_matches
            or not isinstance(message.get('id'), str) or not message['id']
            or not isinstance(session, str) or not session or session != content_session):
        return None
    return message['id'], session, sdk


def report_observation(task, history):
    """Return (report text, progress marker) only for the original execution."""
    history = _object(history)
    if history.get('conversation_id') != task.conversation_id:
        return None
    messages = history.get('messages')
    if not isinstance(messages, list):
        return None
    for message in messages:
        found = research_message(message)
        if not found or found[:2] != (task.tool_message_id, task.upstream_task_id):
            continue
        state = _object(found[2].get('widget_state'))
        if not state:
            return None
        marker = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
        report = _object(state.get('report_message'))
        content = _object(report.get('content'))
        metadata = _object(report.get('metadata'))
        if (state.get('status') == 'completed'
                and _object(report.get('author')).get('role') == 'assistant'
                and report.get('status') == 'finished_successfully'
                and report.get('end_turn') is True
                and report.get('recipient') in (None, 'all')
                and report.get('channel') in (None, 'final')
                and not metadata.get('is_visually_hidden_from_conversation')
                and content.get('content_type') == 'text'):
            parts = content.get('parts')
            body = '\n'.join(part for part in parts if isinstance(part, str)) if isinstance(parts, list) else content.get('text')
            if isinstance(body, str) and body.strip():
                return body, marker
        if state.get('status') != 'completed':
            return None, marker
    return None


def observe_history(task, history, *, now=None):
    observation = report_observation(task, history)
    if observation is None:
        return False
    lease = tasks.acquire_lease(task.attempt_id, owner='parent-history', now=now)
    if not lease:
        return False
    try:
        body, marker = observation
        tasks.observe(task.attempt_id, lease, status='completed' if body else 'running',
                      result_body=body, progress_marker=marker, now=now)
        tasks.reconcile(task.attempt_id, lease, now=now)
    finally:
        tasks.release_lease(task.attempt_id, lease)
    return body is not None


def execution_credential(task):
    with store._connect() as conn:
        row = conn.execute('SELECT token,status FROM accounts WHERE account_id=?', (task.account_id,)).fetchone()
    if not row or row[1] != 'healthy':
        raise HTTPException(503, 'Original research account unavailable')
    return row[0]


def _bound_control(record, body):
    """Observed widget controls only; every action stays on its original task."""
    if body.get('method') != 'tools/call' or body.get('message_id') != record.tool_message_id:
        return False
    params = _object(body.get('params'))
    args = _object(params.get('arguments'))
    name = params.get('name')
    if name == 'subscribe':
        return args == {}
    if name in ('get_state', 'skip_sleep', 'pause', 'stop'):
        return args == {'session_id': record.upstream_task_id}
    if name == 'export':
        return (set(args) <= {'session_id', 'report_message_id', 'export_type'}
                and args.get('session_id') == record.upstream_task_id
                and args.get('export_type') in ('pdf', 'docx')
                and ('report_message_id' not in args or
                     isinstance(args['report_message_id'], str) and bool(args['report_message_id'])))
    return False


async def validate_control_resources(task, body):
    """Validate a supplied report ID, or export the proven session's own report.

    The observed upstream API supports omission of report_message_id. If its
    parent history is unavailable, remove the unverified client ID and retain
    the already-authorized account/parent/tool/session tuple. This never sends
    an unverified report ID or switches to a different execution.
    """
    params = _object(_object(body).get('params'))
    if task is None or params.get('name') != 'export':
        return body
    args = _object(params.get('arguments'))
    if 'report_message_id' not in args:
        return body
    try:
        raw = await _read_history(task, time.monotonic() + 15)
    except Exception:
        raw = None
    if raw is None:
        import copy
        scoped = copy.deepcopy(body)
        scoped['params']['arguments'].pop('report_message_id', None)
        logger.info('[experience] export uses original session report; history unavailable')
        return scoped
    history = _object(raw)
    if history.get('conversation_id') == task.conversation_id:
        for message in history.get('messages', []):
            found = research_message(message)
            if found and found[:2] == (task.tool_message_id, task.upstream_task_id):
                report = _object(_object(found[2].get('widget_state')).get('report_message'))
                if report.get('id') == args['report_message_id']:
                    return body
    raise HTTPException(404, 'Research report not found')


def bound_request(seed, method, path, body):
    """Authorize only original-parent reads and observed research controls.

    Returns an existing task, never admits a new turn or trusts widget state
    supplied by the browser. Unrelated paid/legacy calls keep their old path.
    """
    from gateway.chat_access import current
    context = current()
    path = path.lstrip('/').replace('backend-alt/', 'backend-api/', 1)
    control = method == 'POST' and path == 'backend-api/ecosystem/call_mcp'
    body = _object(body)
    if control:
        if body.get('app_uri') != 'connectors://' + RESOURCE:
            return None
        parent = body.get('conversation_id')
    elif method == 'GET' and path.startswith('backend-api/conversations/'):
        parent = path.removeprefix('backend-api/conversations/')
        if '/' in parent:
            return None
    else:
        return None
    if context is not None and not context.is_trial:
        candidates = usage_details.research_records(conversation_id=parent) if isinstance(parent, str) and parent else []
        owned = [record for record in candidates if record.matches(context) and seed == context.owner]
        if control:
            owned = [record for record in owned if _bound_control(record, body)]
        if owned:
            return owned[-1]
        if candidates and not (context.is_continuation and context.source_entitlement_id == 'trial'):
            raise HTTPException(404, 'Research task not found')
        if not (context.is_continuation and context.source_entitlement_id == 'trial'):
            return None
    candidates = tasks.list_tasks(conversation_id=parent) if isinstance(parent, str) and parent else []
    if not candidates:
        if control:
            from utils.entitlements import active_orders
            auth = store.get_user_auth_by_seed(seed, strict=True)
            if context is None and (not auth or active_orders(auth['email'])):
                return None
            raise HTTPException(404, 'Research task not found')
        return None
    owned = [task for task in candidates if task.seed == seed and task.kind == 'research'
             and (context is None or (seed == context.owner and task.account_id == context.account_id))]
    if control:
        owned = [task for task in owned if _bound_control(task, body)]
    if not owned:
        raise HTTPException(404, 'Research task not found')
    task = owned[-1]
    auth = store.get_user_auth_by_seed(seed, strict=True)
    if not auth or auth.get('email') != task.email or auth.get('status') != 'active':
        raise HTTPException(403, 'Research access unavailable')
    if not (context and context.is_continuation) and (task.settlement == 'released'
            or task.result_expires_at is not None and int(time.time()) >= task.result_expires_at):
        raise HTTPException(410, 'Research result expired')
    return task


class HistoryDelivery(Response):
    """Wrap an actual complete upstream report; ASGI send is the delivery oracle."""
    def __init__(self, response, attempts):
        super().__init__(status_code=response.status_code)
        self.raw_headers = response.raw_headers
        self.response, self.attempts = response, attempts
        self.body = getattr(response, 'body', b'')

    async def __call__(self, scope, receive, send):
        complete = False

        async def delivered(message):
            nonlocal complete
            await send(message)
            if message['type'] == 'http.response.body' and not message.get('more_body', False):
                complete = True
        try:
            await self.response(scope, receive, delivered)
        finally:
            if complete:
                for attempt in self.attempts:
                    tasks.finish_delivery(attempt, complete=True)


def delivery_response(task, response, raw):
    if task is None or response.status_code != 200:
        return response
    try:
        history = json.loads(raw)
    except (ValueError, TypeError):
        return response
    if isinstance(task, usage_details.PaidResearch):
        for candidate in usage_details.research_records(conversation_id=task.conversation_id):
            if (candidate.user_id, candidate.entitlement_id, candidate.account_id, candidate.generation) == (
                    task.user_id, task.entitlement_id, task.account_id, task.generation):
                observe_paid_history(candidate, history)
        return response
    # A cached completion never proves that this response contains the report.
    attempts = []
    for candidate in tasks.list_tasks(seed=task.seed, conversation_id=task.conversation_id):
        found = report_observation(candidate, history)
        if found is not None and found[0] is not None:
            observe_history(candidate, history)
            current = tasks.get_task(candidate.attempt_id)
            if current.upstream_completed_at is not None:
                attempts.append(current.attempt_id)
    return HistoryDelivery(response, attempts) if attempts else response


def observe_paid_history(record, history, *, now=None):
    """The shared trusted-report oracle updates status only, never stores body."""
    # The live widget exposes research_started_at independently of a report.
    # A started-and-stopped task still debits the upstream research bucket.
    from datetime import datetime
    from utils.feature_quota_service import settle_usage
    payload = _object(history)
    if payload.get('conversation_id') == record.conversation_id:
        for message in payload.get('messages', []) if isinstance(payload.get('messages'), list) else []:
            found = research_message(message)
            if not found or found[:2] != (record.tool_message_id, record.upstream_task_id):
                continue
            state = _object(found[2].get('widget_state'))
            started = state.get('research_started_at')
            try:
                stamp = datetime.fromisoformat(started.replace('Z', '+00:00')) if isinstance(started, str) else None
            except ValueError:
                stamp = None
            if stamp is not None and stamp.tzinfo is not None:
                settle_usage(record.request_id, 'consumed')
                if state.get('status') == 'user_stopped':
                    return usage_details.finish(record.request_id, outcome='cancelled', now=now)
    observation = report_observation(record, history)
    if observation is not None and observation[0] is not None:
        result = usage_details.finish(record.request_id, outcome='success', now=now)
        from utils.feature_quota_service import settle_usage
        settle_usage(record.request_id, 'consumed')
        return result
    return False


async def _read_history(task, deadline):
    """One original-account read, shared by both usage and trial recovery."""
    token = execution_credential(task)
    started = store.get_account_snapshot(token=token)
    if started is None or started['account_id'] != task.account_id:
        raise FrontendSessionError('Original research account unavailable')
    client = None
    try:
        async def fetch():
            nonlocal client
            access = await verify_token(token)
            current_token, access = current_frontend_request(started, token, access)
            context = await refresh_cached_frontend(current_token, access or '', get_fp(current_token).copy())
            if context:
                access = context['session']['accessToken']
            current_token, access = current_frontend_request(started, current_token, access)
            if not access:
                raise ValueError('Execution credential unavailable')
            if context:
                if (context.get('stable_account_id') != task.account_id
                        or context.get('req_token') != current_token
                        or context['session']['accessToken'] != access):
                    raise FrontendSessionError('Original research account context changed')
                fp = context['fingerprint'].copy()
                cookies = dict(context['cookies'])
            else:
                fp = get_fp(current_token).copy()
                cookies = get_session_cookie(current_token, access)
            # Verification and SSR can both rotate ST and its route. Create the
            # transport only after resolving the original account's current jar.
            client = Client(proxy=fp.pop('proxy_url', None),
                            impersonate=fp.pop('impersonate', 'safari15_3'), timeout=15)
            headers = extract_header_fp(fp)
            headers.update({'authorization': 'Bearer ' + access, 'origin': 'https://chatgpt.com'})
            response = await client.get(
                pick_chatgpt_base_url().rstrip('/') + '/backend-api/conversations/' + task.conversation_id,
                params={'include_has_versions': 'true', 'num_turns': 10}, headers=headers,
                cookies=cookies, stream=True)
            return await response.atext() if response.status_code == 200 else None
        return await asyncio.wait_for(fetch(), min(15, max(.01, deadline - time.monotonic())))
    finally:
        if client is not None:
            try:
                await asyncio.wait_for(client.close(), 3)
            except Exception as exc:
                logger.warning(f'[experience] client cleanup unavailable kind={type(exc).__name__}')


async def run_once(*, now=None):
    """At most 100 combined records or 45 seconds; no new generation or loop."""
    deadline = time.monotonic() + 45
    ts = int(time.time()) if now is None else now
    # Interleave so neither ledger can consume the entire existing scan budget.
    pending = zip_longest(tasks.list_tasks(pending=True), usage_details.research_records(due_at=ts))
    records = [record for pair in pending for record in pair if record is not None][:100]
    for task in records:
        if time.monotonic() >= deadline:
            break
        ts = int(time.time()) if now is None else now
        if isinstance(task, usage_details.PaidResearch):
            if not usage_details.claim_research_scan(task.request_id, now=ts):
                continue
            try:
                raw = await _read_history(task, deadline)
                if raw is not None:
                    observe_paid_history(task, json.loads(raw), now=ts)
            except Exception as exc:
                logger.warning(f'[experience] paid scan unavailable kind={type(exc).__name__}')
            continue
        lease = tasks.acquire_lease(task.attempt_id, owner='research-scanner', now=ts, ttl=30)
        if not lease:
            continue
        try:
            tasks.reconcile(task.attempt_id, lease, now=ts)
            task = tasks.get_task(task.attempt_id)
            if not (task.depends_on_account and task.kind == 'research'
                    and task.conversation_id and task.upstream_task_id and task.tool_message_id):
                continue
            raw = await _read_history(task, deadline)
            if raw is not None:
                observation = report_observation(task, json.loads(raw))
                if observation:
                    body, marker = observation
                    tasks.observe(task.attempt_id, lease, status='completed' if body else 'running',
                                  result_body=body, progress_marker=marker, now=ts)
            tasks.reconcile(task.attempt_id, lease, now=ts)
        except Exception as exc:
            # Do not invent progress or retry a POST. Existing fault clocks own
            # uncertainty; one broken account must not stop the bounded scan.
            logger.warning(f'[experience] scan unavailable kind={type(exc).__name__}')
        finally:
            tasks.release_lease(task.attempt_id, lease, scanned_at=ts)
