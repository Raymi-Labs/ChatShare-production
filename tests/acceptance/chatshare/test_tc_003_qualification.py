"""TC-003: durable import qualification through existing admin entrypoints.

The runner/report seam was agreed before RED: run_pending_imports(now=None),
and the existing report URL with preview_id + format=json. SQLite, import,
auth/CSRF, qualification and allocation predicates are real. Only upstream
transports and time are synthetic. No Chat generation or real secrets are used.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict, deque
import copy
import importlib
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException
from starlette.requests import Request

import app  # noqa: F401
from chatgpt import authorization, refreshToken
from gateway import admin, admin_pool
from utils import configs, fleet_health, globals, store

NOW = 1800000000
ROOT = Path(__file__).resolve().parents[3]
ADMIN = 'test-admin-password'
CSRF = 'synthetic-import-csrf'


class Response:
    def __init__(self, body=None, *, status=200, headers=None, text=None):
        self.status_code = status
        self.body = copy.deepcopy(body or {})
        self.text = json.dumps(self.body) if text is None else text
        self.headers = {'content-type': 'application/json', **(headers or {})}
        self.cookies = {}

    def json(self):
        return copy.deepcopy(self.body)


class Upstream:
    def __init__(self, records=None, count_file=None):
        self.records = records or []
        self.calls = []
        self.callback = None
        self.count_file = count_file

    async def send(self, method, url, **kwargs):
        parsed = urlsplit(str(url))
        headers = {key.lower(): value for key, value in (kwargs.get('headers') or {}).items()}
        path = parsed.path
        self.calls.append({'method': method, 'path': path})
        bearer = headers.get('authorization', '').removeprefix('Bearer ')
        cookie = headers.get('cookie', '')
        form = kwargs.get('data') or ''
        form = parse_qs(form) if isinstance(form, str) else form
        rt = form.get('refresh_token', [''])
        rt = rt[0] if isinstance(rt, list) else rt
        item = next((record for record in self.records if
                     bearer == record['accessToken'] or
                     (record.get('sessionToken') and record['sessionToken'].removeprefix('sess-') in cookie)
                     or (rt and rt == record.get('refresh_token'))), None)
        assert item is not None, 'Qualification transport lost the imported credential binding'
        failure = item.get('_failure')
        if failure == 'network':
            raise TimeoutError('Synthetic private payload: ' + json.dumps(item))
        if failure == 'challenge':
            return Response(status=403, text='<html>Just a moment...</html>',
                            headers={'content-type': 'text/html', 'cf-mitigated': 'challenge'})
        if path == '/api/auth/session':
            body = {'user': item['user'], 'account': item['account'], 'accessToken': item['accessToken']}
            body.update(item.get('_session_override', {}))
            response = Response(body)
            if self.callback:
                callback, self.callback = self.callback, None
                await callback()
            return response
        if path == '/':
            bootstrap = {'authStatus': 'logged_in', 'session': {'user': item['user'],
                         'account': item['account'], 'accessToken': item['accessToken']}}
            bootstrap.update(item.get('_website_override', {}))
            return Response(text='<script id="client-bootstrap">' + json.dumps(bootstrap) + '</script>')
        if path == '/backend-api/me':
            if self.count_file:
                fd = os.open(self.count_file, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
                try:
                    os.write(fd, b'probe\n')
                finally:
                    os.close(fd)
                await asyncio.sleep(0.15)
            return Response({'id': item.get('_me_user', item['user']['id'])})
        if path == '/backend-api/accounts/check/v4-2023-04-27':
            return Response(item.get('_subscription_response', {'accounts': {
                item['account']['id']: {'account': {'account_id': item['account']['id'],
                    'plan_type': item['account']['planType'], 'is_deactivated': False}}
            }}), status=item.get('_subscription_status', 200))
        if path == '/backend-api/conversation/init' and method == 'POST':
            if failure == 'unknown_service':
                return Response({'future_unknown_shape': True})
            return Response({'limits_progress': [], 'blocked_features': [], 'default_model_slug': 'auto'})
        if path == '/backend-api/settings/user':
            return Response({'settings': {'sunshine': False, 'moonshine': False}})
        if path == '/oauth/token' and method == 'POST':
            return Response({'access_token': item['accessToken'], 'expires_in': 7200})
        raise AssertionError('No observed qualification protocol fixture for ' + method + ' ' + path)


def client_type(upstream):
    class Client:
        def __init__(self, *args, **kwargs):
            pass
        async def request(self, method, url, **kwargs):
            return await upstream.send(method.upper(), url, **kwargs)
        async def get(self, url, **kwargs):
            return await self.request('GET', url, **kwargs)
        async def post(self, url, **kwargs):
            return await self.request('POST', url, **kwargs)
        async def patch(self, url, **kwargs):
            return await self.request('PATCH', url, **kwargs)
        async def close(self):
            pass
        async def discard(self):
            pass
    return Client


@pytest.fixture
def env(db, monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    monkeypatch.setattr(admin, 'admin_password', ADMIN)
    monkeypatch.setattr(admin, 'admin_ip_whitelist', [])
    monkeypatch.setattr(admin, 'rate_limit_buckets', defaultdict(deque))
    for name in ('_previews', '_idempotency', '_tasks', '_refresh_locks'):
        monkeypatch.setattr(admin_pool, name, {})
    for name in ('token_list', 'error_token_list'):
        monkeypatch.setattr(globals, name, [])
    for name in ('seed_map', 'refresh_map', 'fp_map', 'routing_config', 'antiban_dead_tokens', 'antiban_bucket'):
        monkeypatch.setattr(globals, name, {})
    monkeypatch.setattr(configs, 'chatgpt_base_url_list', ['https://chatgpt.test'])
    monkeypatch.setattr(configs, 'proxy_url_list', [])
    upstream = Upstream()
    transport = client_type(upstream)
    monkeypatch.setattr(fleet_health, 'Client', transport)
    monkeypatch.setattr(refreshToken, 'Client', transport)
    yield upstream


def session(env, make_access_token, *, suffix='a', workspace=None, user=None):
    workspace = workspace or 'synthetic-workspace-' + suffix
    user = user or 'synthetic-user-' + suffix
    value = {
        'accessToken': make_access_token(email='owner@example.test', account_id=workspace,
                                        user_id=user, exp=NOW + 7200),
        'sessionToken': 'sess-synthetic-qualification-' + suffix,
        'refresh_token': 'rt_' + ('synthetic-qualification-' + suffix) * 3,
        'id_token': 'synthetic-private-id-' + suffix,
        'client_id': 'synthetic-oauth-client-' + suffix,
        'user': {'id': user, 'email': 'owner@example.test'},
        'account': {'id': workspace, 'planType': 'plus'},
    }
    env.records.append(copy.deepcopy(value))
    return value


def request(*, query='', authorized=True):
    cookie = configs.user_csrf_cookie + '=' + CSRF
    if authorized:
        cookie += '; admin_auth=' + ADMIN
    return Request({'type': 'http', 'method': 'POST', 'path': '/admin/api/pool/accounts/import',
                    'query_string': query.encode(), 'scheme': 'http',
                    'headers': [(b'cookie', cookie.encode())],
                    'server': ('testserver', 80), 'client': ('127.0.0.1', 1)})


async def preview(payload):
    response = await admin_pool.import_accounts(request(), phase='preview', content=json.dumps(payload),
                                                 file=None, csrf_token=CSRF)
    assert response.status_code == 200
    return json.loads(response.body)


async def submit(payload, key='synthetic-batch'):
    prepared = await preview(payload)
    response = await admin_pool.import_accounts(request(), phase='commit', preview_id=prepared['preview_id'],
                                                 idempotency_key=key, csrf_token=CSRF)
    assert response.status_code == 200
    return prepared, json.loads(response.body)


async def report(prepared):
    response = await admin_pool.import_report(request(query='format=json'), preview_id=prepared['preview_id'])
    assert response.status_code == 200
    assert 'application/json' in response.headers['content-type'], 'Import report needs durable per-item JSON'
    return json.loads(response.body)


def runner():
    try:
        module = importlib.import_module('utils.import_qualification')
    except ModuleNotFoundError as exc:
        if exc.name != 'utils.import_qualification':
            raise
        pytest.fail('No durable automatic import qualification worker exists')
    return module.run_pending_imports


def account(payload):
    token = payload.get('sessionToken') or payload['refresh_token']
    row = store.get_account_snapshot(token=token)
    assert row, 'Import lost the persistent account inventory row'
    return row


def qualification(body, index=0):
    value = body['items'][index].get('qualification')
    assert isinstance(value, dict), 'Report must retain a qualification outcome for each submitted item'
    assert value.get('state')
    return value


def assert_qualified(payload):
    row = account(payload)
    assert row['status'] == 'healthy', 'Qualified account never became assignable automatically'
    assert store.get_probe_dimensions(row['token'])['dimensions']['service']['status'] == 'ok'
    assert 'memory_policy' not in store.get_probe_dimensions(row['token'])['dimensions']
    assert authorization._account_is_usable(row['token'])


def no_secrets(body, payload):
    text = json.dumps(body)
    for key in ('accessToken', 'sessionToken', 'refresh_token', 'id_token', 'client_id'):
        if payload.get(key):
            assert payload[key] not in text, 'Public import report leaked ' + key


async def test_submitted_account_is_not_healthy_before_qualification(env, make_access_token):
    payload = session(env, make_access_token)
    await submit(payload)
    assert account(payload)['status'] != 'healthy', 'JSON claims are not upstream health evidence'
    assert not authorization._account_is_usable(account(payload)['token'])
    assert not env.calls, 'Import submission should enqueue durable work before network I/O'


async def test_committed_batch_report_survives_preview_expiry_and_lost_process_cache(env, make_access_token):
    payload = session(env, make_access_token)
    prepared, committed = await submit(payload)
    admin_pool._previews.clear()
    admin_pool._idempotency.clear()
    body = await report(prepared)
    assert committed.get('batch_id') == prepared['preview_id'], 'Commit must expose a durable batch handle'
    assert body['batch_id'] == prepared['preview_id']
    assert len(body['items']) == 1
    assert qualification(body)['state'] == 'pending'
    no_secrets(body, payload)


async def test_qualified_account_automatically_enters_supply_after_real_probes(env, make_access_token):
    payload = session(env, make_access_token)
    prepared, _ = await submit(payload)
    await runner()(now=NOW)
    assert_qualified(payload)
    body = await report(prepared)
    assert qualification(body)['state'] == 'qualified'
    paths = {call['path'] for call in env.calls}
    assert {'/api/auth/session', '/backend-api/me'} <= paths
    assert not any('/settings/' in path for path in paths)
    assert '/backend-api/conversation/init' in paths
    assert all(call['path'] not in ('/backend-api/conversation', '/backend-api/f/conversation') for call in env.calls)


@pytest.mark.parametrize('source', ['session_user', 'session_workspace', 'me_user'])
async def test_untrusted_json_and_jwt_cannot_override_live_identity(env, make_access_token, source):
    payload = session(env, make_access_token)
    live = env.records[0]
    if source == 'me_user':
        live['_me_user'] = 'synthetic-other-live-user'
    else:
        field = 'user' if source == 'session_user' else 'account'
        live['_session_override'] = {field: {**live[field], 'id': 'synthetic-other-live-identity'}}
    prepared, _ = await submit(payload)
    await runner()(now=NOW)
    assert account(payload)['status'] != 'healthy'
    result = qualification(await report(prepared))
    assert result['state'] == 'rejected' and result.get('reason')


@pytest.mark.parametrize('field', ['user', 'account'])
async def test_missing_trusted_session_identity_stays_unverified(env, make_access_token, field):
    payload = session(env, make_access_token)
    env.records[0]['_session_override'] = {field: {}}
    prepared, _ = await submit(payload)
    await runner()(now=NOW)
    assert account(payload)['status'] != 'healthy'
    result = qualification(await report(prepared))
    assert result['state'] != 'qualified' and result.get('reason')


@pytest.mark.parametrize('failure', ['network', 'challenge', 'unknown_service'])
async def test_failed_or_unproven_web_capability_never_becomes_healthy(env, make_access_token, failure):
    payload = session(env, make_access_token)
    env.records[0]['_failure'] = failure
    prepared, _ = await submit(payload)
    await runner()(now=NOW)
    assert account(payload)['status'] != 'healthy'
    result = qualification(await report(prepared))
    assert result['state'] != 'qualified' and result.get('reason')


async def test_rt_only_is_not_chat_supply_even_when_access_token_works(env, make_access_token):
    payload = session(env, make_access_token)
    payload.pop('sessionToken')
    env.records[0].pop('sessionToken')
    prepared, _ = await submit(payload)
    await runner()(now=NOW)
    assert account(payload)['status'] != 'healthy'
    assert not authorization._account_is_usable(account(payload)['token'])
    result = qualification(await report(prepared))
    assert result['state'] != 'qualified' and result['reason'] == 'web_session_missing'


async def test_st_rt_bundle_survives_successful_qualification(env, make_access_token):
    payload = session(env, make_access_token)
    prepared, _ = await submit(payload)
    await runner()(now=NOW)
    assert_qualified(payload)
    bundle = json.loads(account(payload)['refresh_info'])['credential_set']
    assert bundle['session_token'] == payload['sessionToken']
    assert bundle['refresh_token'] == payload['refresh_token']
    assert bundle['id_token'] == payload['id_token']
    assert bundle['client_id'] == payload['client_id']
    no_secrets(await report(prepared), payload)


async def test_one_failed_item_does_not_block_other_account_qualification(env, make_access_token):
    first = session(env, make_access_token)
    second = session(env, make_access_token, suffix='b')
    env.records[0]['_me_user'] = 'synthetic-intruder'
    prepared, _ = await submit([first, second])
    await runner()(now=NOW)
    assert account(first)['status'] != 'healthy'
    assert_qualified(second)
    body = await report(prepared)
    assert qualification(body, 0)['state'] == 'rejected'
    assert qualification(body, 1)['state'] == 'qualified'


async def test_startup_registers_and_executes_persistent_import_queue(env, make_access_token, monkeypatch):
    from api import chat2api
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from gateway import admin_config
    payload = session(env, make_access_token)
    await submit(payload)
    scheduler = AsyncIOScheduler()
    real_start = scheduler.start
    monkeypatch.setattr(scheduler, 'start', lambda: real_start(paused=True))
    monkeypatch.setattr(chat2api, 'scheduler', scheduler)
    monkeypatch.setattr(chat2api, 'initialize_from_env', lambda: None)
    monkeypatch.setattr(admin_config, 'load_persisted_config', lambda: None)
    monkeypatch.setattr(chat2api, 'scheduled_refresh', False)
    monkeypatch.setattr(chat2api, 'enable_session_sticky', False)
    try:
        await chat2api.app_start()
        jobs = [job for job in scheduler.get_jobs()
                if getattr(job.func, '__module__', '') == 'utils.import_qualification']
        assert len(jobs) == 1, 'Startup never schedules the durable import queue'
        job = jobs[0]
        assert job.max_instances == 1 and job.coalesce is True
        assert 0 < job.trigger.interval.total_seconds() <= 60
        await job.func(*job.args, **job.kwargs)
    finally:
        if scheduler.running:
            scheduler.shutdown(wait=False)
    assert_qualified(payload)


CHILD = r'''
import asyncio, importlib.util, json, sys, time
from pathlib import Path
time.time=lambda: 1800000000
path, world_path, count_path = sys.argv[1:]
spec=importlib.util.spec_from_file_location('qualification_fixture', path)
fixture=importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
fixture.store.init_db()
fixture.configs.chatgpt_base_url_list=['https://chatgpt.test']
fixture.configs.proxy_url_list=[]
world=fixture.Upstream(json.loads(Path(world_path).read_text()), count_path)
transport=fixture.client_type(world)
fixture.fleet_health.Client=transport
fixture.refreshToken.Client=transport
runner=fixture.runner()
print('READY',flush=True)
sys.stdin.readline()
asyncio.run(runner(now=1800000000))
print('FINISHED',flush=True)
'''


def run_children(env, tmp_path, *, count=1):
    runner()  # Missing implementation is a meaningful RED, not a child timeout.
    world = tmp_path / 'synthetic-upstream.json'
    world.write_text(json.dumps(env.records))
    probe_count = tmp_path / 'probe-count'
    child_env = {**os.environ, 'PYTHONPATH': str(ROOT), 'FLEET_DB_PATH': store._db_path(),
                 'PYTHON_DOTENV_DISABLED': '1'}
    children = []
    try:
        for _ in range(count):
            child = subprocess.Popen([sys.executable, '-u', '-c', CHILD, __file__, str(world), str(probe_count)],
                                     env=child_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True)
            children.append(child)
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ)
                deadline = time.monotonic() + 15
                while True:
                    assert time.monotonic() < deadline, 'Child did not reach qualification barrier'
                    if not selector.select(timeout=1):
                        continue
                    line = child.stdout.readline()
                    assert line, 'Child exited before qualification barrier'
                    if line.strip() == 'READY':
                        break
        for child in children:
            child.stdin.write('GO\n')
            child.stdin.flush()
        for child in children:
            out, err = child.communicate(timeout=15)
            assert child.returncode == 0, err[-2000:]
            assert 'FINISHED' in out
        return probe_count.read_text().splitlines() if probe_count.exists() else []
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)


async def test_restart_resumes_previously_committed_import_batch(env, make_access_token, tmp_path):
    payload = session(env, make_access_token)
    prepared, _ = await submit(payload)
    assert run_children(env, tmp_path) == ['probe']
    assert_qualified(payload)
    admin_pool._previews.clear()
    assert qualification(await report(prepared))['state'] == 'qualified'


async def test_two_processes_claim_one_qualification_probe(env, make_access_token, tmp_path):
    payload = session(env, make_access_token)
    await submit(payload)
    assert run_children(env, tmp_path, count=2) == ['probe'], 'Two processes probed the same import item'
    assert_qualified(payload)


async def test_late_qualification_cannot_overwrite_newer_credential_import(env, make_access_token):
    payload = session(env, make_access_token)
    prepared, _ = await submit(payload, 'before-refresh')
    original_version = account(payload)['credential_version']
    newer = copy.deepcopy(payload)
    newer['accessToken'] = make_access_token(email='owner@example.test', account_id=payload['account']['id'],
                                           user_id=payload['user']['id'], exp=NOW + 20000, iat=NOW + 1)
    async def reimport():
        await submit(newer, 'newer-refresh')
    env.callback = reimport
    await runner()(now=NOW)
    assert account(newer)['credential_version'] > original_version
    assert json.loads(account(newer)['refresh_info'])['credential_set']['access_token'] == newer['accessToken']
    assert qualification(await report(prepared))['state'] == 'superseded'


async def test_reimport_pending_check_preserves_existing_formal_seat_and_history(env, make_access_token):
    payload = session(env, make_access_token)
    await submit(payload, 'original')
    await runner()(now=NOW)
    assert_qualified(payload)
    token = account(payload)['token']
    store.create_user_with_trial('paid@example.test', password_hash='synthetic', seed='formal-import-user',
                                 status='active', trial_tier='plus', trial_total=3)
    store.upsert_user('formal-import-user', current_account=token, plan_type='plus', status='active')
    store.upsert_conversation('private-import-history', 'formal-import-user', token, 'Private', '1', '1')
    with store._connect() as conn:
        conn.execute("INSERT INTO user_entitlements VALUES('formal-eid','synthetic-owner','plus',?,'adopted')",
                     (account(payload)['account_id'],))
        conn.execute("INSERT INTO entitlement_seats VALUES('formal-eid',?,'formal-source','shared',1,0)",
                     (account(payload)['account_id'],))
        before = conn.execute('SELECT * FROM entitlement_seats').fetchall()
    payload['id_token'] = 'synthetic-newly-imported-id'
    await submit(payload, 'updated-bundle')
    with store._connect() as conn:
        assert conn.execute('SELECT * FROM entitlement_seats').fetchall() == before
    assert store.get_user('formal-import-user')['current_account'] == token
    assert store.list_seed_conversations('formal-import-user')[0]['account'] == token
    assert account(payload)['status'] == 'healthy', 'Pending recheck must not kill an existing qualified binding'


async def test_durable_failure_report_is_private_and_redacts_all_credentials(env, make_access_token):
    payload = session(env, make_access_token)
    env.records[0]['_failure'] = 'network'
    prepared, committed = await submit(payload)
    await runner()(now=NOW)
    body = await report(prepared)
    for result in (prepared, committed, body):
        no_secrets(result, payload)
    with pytest.raises(HTTPException) as denied:
        await admin_pool.import_report(request(query='format=json', authorized=False),
                                       preview_id=prepared['preview_id'])
    assert denied.value.status_code == 401


async def test_observed_transport_control_reaches_existing_health_and_memory_probes(env, make_access_token):
    """GREEN control: these response shapes work with the existing real probes."""
    payload = session(env, make_access_token)
    await submit(payload)
    # This control supplies its own previously admitted inventory state; the
    # import-pending safety requirement is exercised independently above.
    store.set_account_status(payload['sessionToken'], 'healthy')
    status, reason = await fleet_health.check_account_detail(payload['sessionToken'], now=NOW)
    assert status == 'healthy' and reason == 'ok'
    result = await fleet_health._maintain_memory_policy(payload['sessionToken'])
    assert result['status'] == 'ok'
    assert store.account_memory_ready(payload['sessionToken'], now=NOW)
