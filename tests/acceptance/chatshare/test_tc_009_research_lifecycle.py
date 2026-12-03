"""TC-008/009/010: real HTTP admission/delivery plus persistent research runner.

Synthetic upstream transport uses the observed parent messages[] / SDK
widget_state JSON-string report shape, not a browser completion callback. The
SDK's initial venus_widget_state can remain stale after completion. Its async
session is NOT independently readable as a conversation (observed HTTP 404).

Run real backend.reverse_proxy, generation lifetime, trials and SQLite. Replace
only upstream Client/credential website-session I/O; no accounting/parser stubs.
Background seam: async utils.experience_runner.run_once(*, now=None), using
Client.get. Core observe gains optional immutable tool_message_id so a restart
can recover the exact original tool+session within the original parent.
"""
import asyncio
from copy import deepcopy
import importlib
import importlib.util
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from fastapi import HTTPException, Request
from starlette.datastructures import Headers

from gateway import backend, reverseProxy, work_policy
from utils import configs, experience_tasks as tasks, globals, resp_cache, store, trials
from test_memory_fixture_support import prepared_memory_off

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = json.loads((ROOT / 'tests/fixtures/research_widget_lifecycle.json').read_text())
PARENT, TOOL, SESSION = (FIXTURE[k] for k in ('parent_id', 'tool_message_id', 'session_id'))
PATH = 'backend-api/conversations/' + PARENT
NOW = 1_800_000_000
EMAIL, SEED, TOKEN = 'research@example.test', 'research-seed', 'synthetic-research-credential'
REPORT = json.loads(FIXTURE['completed_history']['messages'][0]['metadata']['chatgpt_sdk']['widget_state'])['report_message']['content']['parts'][0]


class Reply:
    status_code = 200
    cookies = {}

    def __init__(self, body=None, frames=None, truncated=False):
        self.body, self.frames, self.truncated = body, frames, truncated
        self.headers = Headers({'content-type': 'text/event-stream' if frames is not None else 'application/json'})

    def json(self):
        return deepcopy(self.body)

    async def atext(self):
        value = json.dumps(self.body)
        return value[:-12] if self.truncated else value

    async def acontent(self):
        return (await self.atext()).encode()

    async def aiter_content(self):
        for frame in self.frames:
            yield ('data: ' + json.dumps(frame) + '\n\n').encode()
        yield b'data: [DONE]\n\n'


@pytest.fixture
def env(db, monkeypatch):
    clock = [NOW]
    monkeypatch.setattr(store.time, 'time', lambda: clock[0])
    monkeypatch.setattr(configs, 'enable_antiban', False)
    monkeypatch.setattr(configs, 'scheduled_refresh', False)
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 10)
    monkeypatch.setattr(reverseProxy, 'force_no_history', False)
    monkeypatch.setattr(globals, 'seed_map', {})
    monkeypatch.setattr(globals, 'conversation_map', {})
    work_policy._catalogs.clear()
    resp_cache.invalidate_all()
    store.upsert_account(TOKEN, token_type='access', plan_type='plus', status='healthy')
    prepared_memory_off(TOKEN, now=NOW)
    for email, seed in ((EMAIL, SEED), ('other@example.test', 'other-seed')):
        store.create_user_with_trial(email, password_hash='synthetic', seed=seed,
                                     status='active', trial_tier='plus', trial_total=3)
        store.upsert_user(seed, current_account=TOKEN, plan_type='plus', status='trial')
        globals.seed_map[seed] = {'token': TOKEN, 'plan_type': 'plus', 'conversations': []}
    state = SimpleNamespace(clock=clock, calls=[], submissions=0, pre_submit=[],
                            frames=deepcopy(FIXTURE['start_frames']),
                            history=deepcopy(FIXTURE['completed_history']), truncate_history=False,
                            aid=store.get_account(TOKEN)['account_id'])

    class Transport:
        def __init__(self, *args, **kwargs):
            pass

        async def get(self, url, **kwargs):
            return await self.request('GET', url, **kwargs)

        async def post(self, url, **kwargs):
            return await self.request('POST', url, **kwargs)

        async def request(self, method, url, **kwargs):
            path = urlsplit(url).path
            state.calls.append((method, path, kwargs))
            if path == '/backend-api/models':
                return Reply({'models': [{'slug': 'gpt-4o', 'is_work_mode_model': False}, {'slug': 'gpt-5-6-thinking', 'is_work_mode_model': False}]})
            if method == 'POST' and path == '/backend-api/conversation':
                state.submissions += 1
                with store._connect() as conn:
                    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='experience_tasks'").fetchone()
                    state.pre_submit.append(conn.execute(
                        'SELECT attempt_id,submission_count,settlement FROM experience_tasks').fetchall() if exists else [])
                return Reply(frames=state.frames)
            if method == 'GET' and path == '/' + PATH:
                return Reply(state.history, truncated=state.truncate_history)
            if method == 'POST' and path == '/backend-api/ecosystem/call_mcp':
                return Reply(FIXTURE['get_state_response'])
            raise AssertionError('Unexpected upstream endpoint: ' + method + ' ' + path)

        async def close(self):
            pass

        async def discard(self):
            pass

    async def credential(token):
        return 'synthetic-at-for-' + token

    async def no_session(*args, **kwargs):
        return None

    async def bound_token(seed):
        # Credential lookup is an upstream boundary; user/quota/owner checks
        # still execute in the real backend, tiers and trial modules.
        return store.get_user(seed)['current_account']

    monkeypatch.setattr(reverseProxy, 'Client', Transport)
    monkeypatch.setattr(reverseProxy, 'verify_token', credential)
    monkeypatch.setattr(reverseProxy, 'refresh_cached_frontend', no_session)
    monkeypatch.setattr(reverseProxy, 'get_real_req_token', bound_token)
    monkeypatch.setattr(reverseProxy, 'get_session_cookie', lambda *args: {})
    monkeypatch.setattr(reverseProxy, 'get_fp', lambda token: {})
    monkeypatch.setattr(reverseProxy, 'pick_chatgpt_base_url', lambda: 'https://chatgpt.com')
    state.Transport, state.credential, state.no_session = Transport, credential, no_session
    state.monkeypatch = monkeypatch
    return state


def balance(used, reserved):
    value = trials.trial_state(EMAIL, strict=True)
    assert (value['used'], value['reserved'], value['remaining']) == (used, reserved, 3-used-reserved)


def rows():
    with store._connect() as conn:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='experience_tasks'").fetchone()
        ids = conn.execute('SELECT attempt_id FROM experience_tasks').fetchall() if exists else []
    return [tasks.get_task(row[0]) for row in ids]


def http(method='POST', path='backend-api/conversation', *, body=None, seed=SEED, interrupt=False):
    if body is None and method == 'POST':
        body = {'action': 'next', 'model': 'gpt-5-6-thinking', 'messages': [
            {'id': '66666666-6666-4666-8666-666666666666', 'author': {'role': 'user'},
             'content': {'content_type': 'text', 'parts': ['Please research SQLite atomic transactions.']}}]}
    scope = {'type': 'http', 'method': method, 'path': '/' + path, 'scheme': 'https',
             'server': ('mirror.example.test', 443), 'query_string': b'include_has_versions=true&num_turns=10',
             'headers': [(b'host', b'mirror.example.test'), (b'cookie', ('token=' + seed).encode()),
                         (b'content-type', b'application/json')], 'asgi': {'version': '3.0', 'spec_version': '2.4'}}
    messages, supplied = [], False

    async def receive():
        nonlocal supplied
        if not supplied:
            supplied = True
            return {'type': 'http.request', 'body': json.dumps(body).encode() if body is not None else b'',
                    'more_body': False}
        await asyncio.Future()

    async def send(message):
        if interrupt and message['type'] == 'http.response.body':
            raise OSError('synthetic client disconnected before complete body delivery')
        messages.append(message)

    async def run():
        try:
            response = await backend.reverse_proxy(Request(scope, receive), path)
            await response(scope, receive, send)
        except HTTPException as exc:
            return exc.status_code, b''
        return next(m['status'] for m in messages if m['type'] == 'http.response.start'), \
            b''.join(m.get('body', b'') for m in messages)

    return asyncio.run(asyncio.wait_for(run(), timeout=5))


def started(env, *, spent=2, explicit=False):
    for _ in range(spent):
        assert trials.settle(trials.reserve(SEED), SEED)
    body = None
    if explicit:
        body = {'model': 'gpt-5-6-thinking', 'system_hints': ['plugin:connector_openai_deep_research'],
                'messages': [{'author': {'role': 'user'}, 'content': {'content_type': 'text',
                              'parts': ['Research SQLite atomic transactions.']}}]}
    status, _ = http(body=body)
    assert status == 200
    found = rows()
    assert len(found) == 1, 'HTTP generation must attach a durable attempt before upstream submission'
    task = found[0]
    assert (task.conversation_id, task.upstream_task_id, task.tool_message_id) == (PARENT, SESSION, TOOL)
    return task


def runner(env):
    assert importlib.util.find_spec('utils.experience_runner') is not None, 'Missing persistent upstream research scanner'
    module = importlib.import_module('utils.experience_runner')
    assert inspect.iscoroutinefunction(getattr(module, 'run_once', None)), 'run_once must be an async bounded scan'
    env.monkeypatch.setattr(module, 'Client', env.Transport)
    # Only real credential/session I/O seams, when imported by the runner.
    for name, value in [('verify_token', env.credential), ('refresh_cached_frontend', env.no_session),
                        ('get_session_cookie', lambda *a: {}), ('get_fp', lambda token: {}),
                        ('pick_chatgpt_base_url', lambda: 'https://chatgpt.com')]:
        if hasattr(module, name):
            env.monkeypatch.setattr(module, name, value)
    return module


def scan(env):
    module = runner(env)
    asyncio.run(asyncio.wait_for(module.run_once(now=env.clock[0]), timeout=5))


def recovering(env, *, spent=2):
    # This independent core-seeded path keeps scan/delivery evidence reachable
    # even when the HTTP-admission increment is still RED.
    assert 'tool_message_id' in inspect.signature(tasks.observe).parameters, \
        'Recovery must durably bind the original tool message as well as parent/session'
    for _ in range(spent):
        assert trials.settle(trials.reserve(SEED), SEED)
    rid = trials.reserve(SEED)
    tasks.attach_attempt('recovering', email=EMAIL, seed=SEED, account_id=env.aid,
                         reservation_id=rid, kind='research', now=NOW)
    lease = tasks.acquire_lease('recovering', owner='previous-process', now=NOW, ttl=1)
    assert tasks.record_submission('recovering', lease, now=NOW)
    assert tasks.observe('recovering', lease, status='running', conversation_id=PARENT,
                         upstream_task_id=SESSION, tool_message_id=TOOL, now=NOW)
    globals.seed_map[SEED]['conversations'] = [PARENT]
    store.upsert_conversation(PARENT, seed=SEED, account=TOKEN, title='Synthetic research',
                              create_time=str(NOW), update_time=str(NOW))
    env.clock[0] = NOW + 240
    return tasks.get_task('recovering')


@pytest.mark.parametrize('explicit', [False, True], ids=['automatic-tool', 'explicit-research-hint'])
def test_tc_009_third_admission_is_durable_before_upstream_submission(env, explicit):
    started(env, explicit=explicit)
    assert env.pre_submit[0] and env.pre_submit[0][0][1:] == (1, 'reserved')
    balance(2, 1)
    assert env.submissions == 1


def test_tc_008_start_tool_and_done_are_not_a_delivered_research_report(env):
    for _ in range(2):
        assert trials.settle(trials.reserve(SEED), SEED)
    assert http()[0] == 200
    balance(2, 1)
    assert len(rows()) == 1
    task = rows()[0]
    assert task.kind == 'research' and task.settlement == 'reserved'
    assert task.result_body is None


def test_tc_008_plain_chat_still_settles_one_success(env):
    env.frames = [{'conversation_id': PARENT, 'message': {
        'author': {'role': 'assistant'}, 'status': 'finished_successfully', 'end_turn': True,
        'recipient': 'all', 'content': {'content_type': 'text', 'parts': ['Synthetic normal answer']}}}]
    assert http()[0] == 200
    balance(1, 0)


def test_tc_009_scanner_uses_parent_and_current_credential_after_rotation(env):
    recovering(env)
    assert store.rename_account(TOKEN, 'synthetic-rotated')
    scan(env)
    task = tasks.get_task('recovering')
    assert task.phase == 'delivery_ready' and task.result_body == REPORT
    assert task.settlement == 'reserved' and not task.depends_on_account
    calls = [call for call in env.calls if call[1] == '/' + PATH]
    assert len(calls) == 1
    assert calls[0][2]['headers']['authorization'] == 'Bearer synthetic-at-for-synthetic-rotated'
    assert env.submissions == 0
    balance(2, 1)


def test_tc_009_completed_widget_state_beats_stale_initial_venus_state(env):
    recovering(env)
    scan(env)
    assert tasks.get_task('recovering').result_body == REPORT
    balance(2, 1)


@pytest.mark.parametrize('mismatch', ['parent', 'tool', 'session', 'content-session', 'tool-role', 'report-role', 'report-incomplete', 'thoughts-only'])
def test_tc_009_scanner_rejects_other_execution_or_nonfinal_report(env, mismatch):
    recovering(env)
    message = env.history['messages'][0]
    sdk = message['metadata']['chatgpt_sdk']
    if mismatch == 'parent':
        env.history['conversation_id'] = '77777777-7777-4777-8777-777777777777'
    elif mismatch == 'tool':
        message['id'] = '77777777-7777-4777-8777-777777777777'
    elif mismatch == 'session':
        sdk['tool_response_metadata']['async_task_conversation_id'] = 'other-session'
    elif mismatch == 'content-session':
        message['content']['text'] = json.dumps({'session_id': 'other-session'})
    elif mismatch == 'tool-role':
        message['author']['role'] = 'user'
    elif mismatch == 'thoughts-only':
        sdk.pop('widget_state')
        sdk.update(FIXTURE['get_state_response'])
    else:
        state = json.loads(sdk['widget_state'])
        if mismatch == 'report-role':
            state['report_message']['author']['role'] = 'user'
        else:
            state['report_message']['end_turn'] = False
        sdk['widget_state'] = json.dumps(state)
    scan(env)
    assert tasks.get_task('recovering').result_body is None
    balance(2, 1)


def test_tc_008_first_complete_official_history_response_settles_once(env):
    recovering(env)
    scan(env)
    assert http('GET', PATH)[0] == 200
    balance(3, 0)
    assert tasks.get_task('recovering').settlement == 'settled'
    # No optional reread promise: a repeated request may succeed or be denied;
    # neither may debit a fourth time or launch the upstream generation again.
    http('GET', PATH)
    balance(3, 0)
    assert env.submissions == 0


def test_tc_009_disconnected_json_delivery_retains_third_reservation(env):
    recovering(env)
    scan(env)
    with pytest.raises((OSError, BaseExceptionGroup)):
        http('GET', PATH, interrupt=True)
    balance(2, 1)
    assert tasks.get_task('recovering').settlement == 'reserved'
    assert http('GET', PATH)[0] == 200
    balance(3, 0)


def test_tc_010_other_user_cannot_read_or_control_bound_research(env):
    recovering(env)
    scan(env)
    before = len(env.calls)
    assert http('GET', PATH, seed='other-seed')[0] in (403, 404)
    assert http(path='backend-api/ecosystem/call_mcp', seed='other-seed',
                body=FIXTURE['control_request'])[0] in (403, 404)
    assert len(env.calls) == before
    balance(2, 1)


@pytest.mark.parametrize('name', ['get_state', 'subscribe', 'skip_sleep', 'pause', 'stop'])
def test_tc_008_bound_control_actions_do_not_take_new_quota(env, name):
    recovering(env)
    control = deepcopy(FIXTURE['control_request'])
    control['params'] = {'name': name, 'arguments': {'session_id': SESSION} if name != 'subscribe' else {}}
    assert http(path='backend-api/ecosystem/call_mcp', body=control)[0] == 200
    balance(2, 1)
    assert tasks.get_task('recovering').result_body is None
    assert env.submissions == 0


def test_tc_008_forged_client_widget_state_is_not_completion_evidence(env):
    recovering(env)
    control = deepcopy(FIXTURE['control_request'])
    control['widget_state'] = env.history['messages'][0]['metadata']['chatgpt_sdk']['widget_state']
    http(path='backend-api/ecosystem/call_mcp', body=control)
    assert tasks.get_task('recovering').result_body is None
    balance(2, 1)


def test_tc_008_unbound_or_unknown_control_is_not_free_generation(env):
    recovering(env)
    for change in ('unknown', 'tool', 'session'):
        control = deepcopy(FIXTURE['control_request'])
        if change == 'unknown':
            control['params']['name'] = 'unproven_new_generation'
        elif change == 'tool':
            control['message_id'] = '77777777-7777-4777-8777-777777777777'
        else:
            control['params']['arguments']['session_id'] = 'other-session'
        before = len(env.calls)
        assert http(path='backend-api/ecosystem/call_mcp', body=control)[0] in (400, 403, 404, 422)
        assert len(env.calls) == before
    balance(2, 1)


def test_tc_010_expired_report_cannot_be_delivered_from_upstream_or_cache(env):
    recovering(env)
    scan(env)
    env.clock[0] += 86400
    status, body = http('GET', PATH)
    assert status in (403, 404, 410) or REPORT.encode() not in body
    scan(env)
    balance(2, 0)
    assert tasks.get_task('recovering').result_body is None


def test_tc_009_restart_scans_original_task_without_posting_generation(env, tmp_path):
    recovering(env)
    # Fresh process/real same SQLite; inject only one synthetic HTTP GET client.
    # No copied process globals, no attach/reserve/submit in the child.
    runner(env)
    (tmp_path / 'version.txt').write_text('1.8.8-test\n')
    (tmp_path / 'data').mkdir(exist_ok=True)
    code = '''
import asyncio, json, sys
from utils import store, experience_tasks
from utils import experience_runner as runner
store.init_db()
history=json.loads(sys.argv[1]); calls=[]
class Reply:
    status_code=200
    def json(self): return history
    async def atext(self): return json.dumps(history)
class Client:
    def __init__(self,*a,**k): pass
    async def get(self,url,**kwargs): calls.append(url); return Reply()
    async def close(self): pass
async def token(value): return 'synthetic-current-access'
async def no_session(*a,**k): return None
runner.Client=Client
if hasattr(runner,'verify_token'): runner.verify_token=token
if hasattr(runner,'refresh_cached_frontend'): runner.refresh_cached_frontend=no_session
if hasattr(runner,'get_fp'): runner.get_fp=lambda token: {}
if hasattr(runner,'get_session_cookie'): runner.get_session_cookie=lambda *a: {}
if hasattr(runner,'pick_chatgpt_base_url'): runner.pick_chatgpt_base_url=lambda: 'https://chatgpt.com'
asyncio.run(asyncio.wait_for(runner.run_once(now=int(sys.argv[2])),5))
task=experience_tasks.get_task('recovering')
print(json.dumps({'calls':calls,'phase':task.phase,'count':task.submission_count,'result':task.result_body}))
'''
    result = subprocess.run([sys.executable, '-c', code, json.dumps(env.history), str(env.clock[0])],
                            cwd=tmp_path, env={**os.environ, 'PYTHONPATH': str(ROOT),
                            'PYTHON_DOTENV_DISABLED': '1', 'FLEET_DB_PATH': store._db_path()},
                            text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr[-2000:]
    state = json.loads(result.stdout.strip().splitlines()[-1])
    assert state['phase'] == 'delivery_ready' and state['result'] == REPORT
    assert state['count'] == 1 and len(state['calls']) == 1
    assert urlsplit(state['calls'][0]).path == '/' + PATH
    balance(2, 1)


def test_tc_009_app_start_registers_real_background_scan(env, monkeypatch):
    from api import chat2api
    from gateway import admin_config

    jobs = []
    scheduler = SimpleNamespace(add_job=lambda **kw: jobs.append(kw), start=lambda: None)
    monkeypatch.setattr(chat2api, 'scheduler', scheduler)
    monkeypatch.setattr(chat2api, 'initialize_from_env', lambda: None)
    monkeypatch.setattr(admin_config, 'load_persisted_config', lambda: None)
    monkeypatch.setattr(chat2api, 'scheduled_refresh', False)
    monkeypatch.setattr(chat2api, 'enable_session_sticky', False)
    asyncio.run(asyncio.wait_for(chat2api.app_start(), timeout=5))
    relevant = [job for job in jobs if getattr(job['func'], '__module__', '') == 'utils.experience_runner']
    assert relevant, 'Application startup must schedule the persistent research scanner'
    assert all(job.get('max_instances') == 1 and job.get('coalesce') is True for job in relevant)


def test_tc_008_plain_chat_also_attaches_before_submission(env):
    env.frames = [{'conversation_id': PARENT, 'message': {
        'author': {'role': 'assistant'}, 'status': 'finished_successfully', 'end_turn': True,
        'content': {'content_type': 'text', 'parts': ['Synthetic normal answer']}}}]
    assert http()[0] == 200
    assert env.pre_submit[0] and env.pre_submit[0][0][1:] == (1, 'reserved')
    assert len(rows()) == 1 and rows()[0].settlement == 'settled'
    balance(1, 0)


def test_tc_009_parent_response_before_scanner_still_completes_original_attempt(env):
    recovering(env)
    assert http('GET', PATH)[0] == 200
    task = tasks.get_task('recovering')
    assert task.settlement == 'settled'
    assert task.submission_count == 1 and env.submissions == 0
    balance(3, 0)


def test_tc_009_partial_upstream_json_never_counts_as_complete_delivery(env):
    recovering(env)
    # No scanner copy exists yet: this truncated first response cannot prove
    # the report was complete or fully delivered.
    env.truncate_history = True
    http('GET', PATH)
    balance(2, 1)
    assert tasks.get_task('recovering').settlement == 'reserved'


@pytest.mark.parametrize('change', ['session', 'message', 'extra', 'owner'])
def test_start_research_rejects_unbound_control(env, change):
    recovering(env)
    control = deepcopy(FIXTURE['control_request'])
    control['params'] = {'name': 'skip_sleep', 'arguments': {'session_id': SESSION}}
    seed = SEED
    if change == 'session':
        control['params']['arguments']['session_id'] = 'other-session'
    elif change == 'message':
        control['message_id'] = '77777777-7777-4777-8777-777777777777'
    elif change == 'extra':
        control['params']['arguments']['prompt'] = 'Start another task'
    else:
        seed = 'other-seed'
    before = len(env.calls)
    assert http(path='backend-api/ecosystem/call_mcp', body=control, seed=seed)[0] in (403, 404)
    assert len(env.calls) == before
    balance(2, 1)


@pytest.mark.parametrize('export_type', ['pdf', 'docx'])
def test_bound_report_export_reaches_upstream_without_new_quota(env, export_type):
    recovering(env)
    runner(env)
    report = json.loads(env.history['messages'][0]['metadata']['chatgpt_sdk']['widget_state'])['report_message']
    control = deepcopy(FIXTURE['control_request'])
    control['params'] = {'name': 'export', 'arguments': {
        'session_id': SESSION, 'report_message_id': report['id'], 'export_type': export_type}}
    for _ in range(2):
        assert http(path='backend-api/ecosystem/call_mcp', body=control)[0] == 200
    posts = [call for call in env.calls if call[0] == 'POST']
    assert len(posts) == 2
    assert json.loads(posts[-1][2]['data'])['params'] == control['params']
    assert env.submissions == 0
    balance(2, 1)


@pytest.mark.parametrize('change', ['report', 'format', 'session', 'shared', 'extra', 'owner'])
def test_report_export_rejects_foreign_resources_before_export(env, change):
    recovering(env)
    runner(env)
    report = json.loads(env.history['messages'][0]['metadata']['chatgpt_sdk']['widget_state'])['report_message']
    control = deepcopy(FIXTURE['control_request'])
    args = {'session_id': SESSION, 'report_message_id': report['id'], 'export_type': 'pdf'}
    control['params'] = {'name': 'export', 'arguments': args}
    seed = SEED
    if change == 'report': args['report_message_id'] = 'foreign-report'
    elif change == 'format': args['export_type'] = 'executable'
    elif change == 'session': args['session_id'] = 'foreign-session'
    elif change == 'shared': args['shared_conversation_id'] = 'foreign-share'
    elif change == 'extra': args['prompt'] = 'generate something else'
    else: seed = 'other-seed'
    assert http(path='backend-api/ecosystem/call_mcp', body=control, seed=seed)[0] in (403, 404)
    assert not [call for call in env.calls if call[0] == 'POST']
    balance(2, 1)
