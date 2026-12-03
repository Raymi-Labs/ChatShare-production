import asyncio
import io
import json
import time
import zipfile
from urllib.parse import parse_qs, urlsplit

import pytest

from mirror import config, support_download
from mirror.ledger_sync import LedgerSync
from tests.conftest import ACCOUNT
from tests.final_harness import Upstream, setup


KEY = 'support-fixture-key'
SUPPORT_KEY = 'operator-fixture-key-not-for-production'
TARGET = {'account_id': ACCOUNT, 'seat': 'pb-1', 'case_id': 'case-42',
          'conversation': 'owned-chat', 'message': 'tool-message', 'filename': 'slides.pptx'}
DESCRIPTOR = '/backend-api/conversation/owned-chat/interpreter/download'
LIBRARY = '/backend-api/files/library/files/libfile_single/download_redirect'
CONTENT = '/backend-api/estuary/content?id=file_generated&sig=fixture'
OPERATOR = {'x-chatshare-support-key': SUPPORT_KEY}


def package():
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w') as result:
        for path, tag, namespace in (
            ('[Content_Types].xml', 'Types', 'http://schemas.openxmlformats.org/package/2006/content-types'),
            ('_rels/.rels', 'Relationships', 'http://schemas.openxmlformats.org/package/2006/relationships'),
            ('ppt/presentation.xml', 'presentation', 'http://schemas.openxmlformats.org/presentationml/2006/main'),
            ('ppt/slides/slide1.xml', 'sld', 'http://schemas.openxmlformats.org/presentationml/2006/main'),
        ):
            result.writestr(path, f'<{tag} xmlns="{namespace}"/>')
    return output.getvalue()


@pytest.fixture
def configured(monkeypatch):
    state = {'value': True, 'lease_id': 'fixture-lease', 'ends_at': int(time.time()) + 60}

    async def hydrate(self, account):
        return {'owned': {}, 'released': {}, 'counters': {}}

    async def binding(self, account, seat, conversation, instance):
        if state['value'] and (account, seat, conversation) == (ACCOUNT, 'pb-1', 'owned-chat'):
            return {'binding_id': 'b-1', 'lease_id': state['lease_id'], 'ends_at': state['ends_at']}
        return None

    monkeypatch.setattr(LedgerSync, 'hydrate', hydrate)
    monkeypatch.setattr(LedgerSync, 'support_binding', binding)
    pool, client, calls, upstream = setup(monkeypatch, managed_sessions=True,
        control_key=KEY, control_origin='http://127.0.0.1:1', support_download_enabled=True,
        support_download_operator_key=SUPPORT_KEY,
        plan_type='plus')
    book = pool.ledger(ACCOUNT)
    book.bind('pb-1', 'b-1')
    book.bind('pb-2', 'b-2')
    book.scoped('pb-1', 'b-1').claim('owned-chat', 'pb-1')
    upstream[DESCRIPTOR] = Upstream(json.dumps({'status': 'success', 'download_url': 'https://chatgpt.com' + LIBRARY}).encode())
    upstream['/backend-api/conversation/owned-chat'] = Upstream(json.dumps({'conversation_id': 'owned-chat',
        'mapping': {'tool-message': {'message': {'id': 'tool-message', 'author': {'role': 'assistant'},
            'content': {'parts': ['[PPTX](sandbox:/mnt/data/slides.pptx)']}}}}}).encode())
    upstream[LIBRARY] = Upstream(status=302, headers=[('location', 'https://chatgpt.com' + CONTENT)])
    upstream[urlsplit(CONTENT).path] = Upstream(package(), 'application/vnd.openxmlformats-officedocument.presentationml.presentation')
    return pool, client, calls, upstream, state


async def test_operator_borrows_existing_seat_and_releases_after_check(configured, capsys):
    pool, client, calls, _, _ = configured
    try:
        async with client:
            assert (await client.post(support_download.VERIFY, json=TARGET)).status_code == 403
            assert (await client.post(support_download.VERIFY, json=TARGET,
                                      headers={'x-mirror-internal-key': KEY})).status_code == 403
            answer = await client.post(support_download.VERIFY, json=TARGET, headers=OPERATOR)
            assert answer.status_code == 200, answer.text
            result = answer.json()
            assert result == {'verified': True, 'bytes': len(package()), 'slides': 1,
                              'audit_id': result['audit_id']}
            events = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{')]
            assert [event['evt'] for event in events if result['audit_id'] in event['detail']] == [
                'support_download.open', 'support_download.verified', 'support_download.close']
            assert answer.headers['cache-control'] == 'no-store'
            assert 'set-cookie' not in answer.headers
            visited = [urlsplit(target) for target, _ in calls if target != 'refresh']
            assert [url.path for url in visited] == ['/backend-api/conversation/owned-chat', DESCRIPTOR, LIBRARY, urlsplit(CONTENT).path]
            assert parse_qs(visited[1].query) == {'message_id': ['tool-message'],
                'sandbox_path': ['/mnt/data/slides.pptx'], 'download_intent': ['true']}
    finally:
        await pool.aclose()


@pytest.mark.parametrize('kind', ['plain', 'ambiguous', 'workspace', 'unsafe'])
async def test_case_with_only_conversation_and_filename(configured, kind):
    pool, client, calls, upstream, _ = configured
    history_route = '/backend-api/conversation/owned-chat'
    history = json.loads(upstream[history_route].body)
    if kind == 'ambiguous':
        history['mapping']['another-message'] = {'message': {
            **history['mapping']['tool-message']['message'], 'id': 'another-message'}}
    elif kind in ('workspace', 'unsafe'):
        folder = 'job%20skills' if kind == 'workspace' else 'x/%2e%2e'
        history['mapping']['tool-message']['message']['content']['parts'] = [f'[PPTX](sandbox:/workspace/{folder}/slides.pptx)']
    upstream[history_route] = Upstream(json.dumps(history).encode())
    try:
        async with client:
            target = {k: v for k, v in TARGET.items() if k != 'message'}
            answer = await client.post(support_download.VERIFY, json=target, headers=OPERATOR)
            visited = [urlsplit(target).path for target, _ in calls if target != 'refresh']
            if kind in ('ambiguous', 'unsafe'):
                assert answer.status_code == 424
                assert answer.json()['stage'] == 'file_reference'
                assert visited == [history_route]
            else:
                assert answer.status_code == 200, answer.text
                assert visited == [history_route, DESCRIPTOR, LIBRARY, urlsplit(CONTENT).path]
                if kind == 'workspace':
                    descriptor_url = next(url for url, _ in calls if url != 'refresh' and urlsplit(url).path == DESCRIPTOR)
                    assert parse_qs(urlsplit(descriptor_url).query)['sandbox_path'] == ['/workspace/job skills/slides.pptx']
    finally:
        await pool.aclose()


@pytest.mark.parametrize('condition', ['other-seat', 'bad-file', 'expired', 'revoked', 'rebound', 'foreign-redirect', 'invalid-pptx'])
async def test_support_verification_fails_closed(configured, condition):
    pool, client, calls, upstream, state = configured
    try:
        async with client:
            target = dict(TARGET)
            if condition == 'other-seat':
                target['seat'] = 'pb-2'
            if condition == 'bad-file':
                target['filename'] = '../slides.pptx'
            if condition == 'expired':
                state['ends_at'] = int(time.time()) - 1
            if condition == 'revoked':
                state['value'] = False
            if condition == 'rebound':
                pool.ledger(ACCOUNT).bind('pb-1', 'b-2')
            if condition == 'foreign-redirect':
                upstream[LIBRARY] = Upstream(status=302, headers=[('location', 'https://foreign.invalid/ppt')])
            if condition == 'invalid-pptx':
                upstream[urlsplit(CONTENT).path] = Upstream(b'<html>signed out</html>', 'application/octet-stream')
            answer = await client.post(support_download.VERIFY, json=target, headers=OPERATOR)
            assert answer.status_code == (400 if condition == 'bad-file' else 424), answer.text
            if condition in ('bad-file', 'other-seat', 'expired', 'revoked', 'rebound'):
                assert not calls
            if condition == 'foreign-redirect':
                assert all('foreign.invalid' not in target for target, _ in calls)
            if condition == 'invalid-pptx':
                assert answer.json()['stage'] == 'invalid_pptx'
    finally:
        await pool.aclose()


async def test_release_during_the_download_blocks_next_hop(configured):
    pool, client, calls, upstream, state = configured
    descriptor = upstream[DESCRIPTOR]

    def revoke():
        state['lease_id'] = 'replacement-lease'
        return descriptor

    upstream[DESCRIPTOR] = revoke
    try:
        async with client:
            answer = await client.post(support_download.VERIFY, json=TARGET, headers=OPERATOR)
            assert answer.status_code == 424, answer.text
            assert [urlsplit(target).path for target, _ in calls if target != 'refresh'] == [
                '/backend-api/conversation/owned-chat', DESCRIPTOR]
    finally:
        await pool.aclose()


async def test_timeout_releases_diagnostic_slot_without_exposing_file(configured, monkeypatch, capsys):
    pool, client, _, _, _ = configured
    entered = asyncio.Event()
    original = support_download.verify

    async def stalled(*args):
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(support_download, 'verify', stalled)
    monkeypatch.setattr(support_download, 'TTL', 0.25)
    try:
        async with client:
            first = asyncio.create_task(client.post(support_download.VERIFY, json=TARGET, headers=OPERATOR))
            await asyncio.wait_for(entered.wait(), 2)
            assert (await client.post(support_download.VERIFY, json=TARGET, headers=OPERATOR)).status_code == 429
            timed_out = await first
            assert timed_out.status_code == 424
            assert timed_out.json()['stage'] == 'timeout'
            audit_id = timed_out.json()['audit_id']
            assert any('support_download.close' in line and audit_id in line
                       for line in capsys.readouterr().out.splitlines())
            assert pool.ledger(ACCOUNT).current('pb-1', 'b-1')
            monkeypatch.setattr(support_download, 'verify', original)
            monkeypatch.setattr(support_download, 'TTL', 30)
            assert (await client.post(support_download.VERIFY, json=TARGET, headers=OPERATOR)).status_code == 200
    finally:
        await pool.aclose()


@pytest.mark.parametrize('settings', [{}, {'support_download_enabled': True, 'support_download_operator_key': KEY},
    {'support_download_enabled': True, 'support_download_operator_key': SUPPORT_KEY, 'public_benefit': True}])
async def test_no_operator_route_without_distinct_key_and_commercial_opt_in(monkeypatch, settings):
    pool, client, calls, _ = setup(monkeypatch, managed_sessions=True, control_key=KEY,
                                  control_origin='http://127.0.0.1:1', **settings)
    try:
        assert not any(route.path == support_download.VERIFY for route in client._transport.app.routes)
        assert not calls
    finally:
        await client.aclose()
        await pool.aclose()


def test_opt_in_requires_private_regular_key_file(tmp_path, monkeypatch):
    key = tmp_path / 'support-download.key'
    assert config._mounted_support_key(key) == ''
    key.write_text(SUPPORT_KEY)
    key.chmod(0o644)
    assert config._mounted_support_key(key) == ''
    key.chmod(0o600)
    assert config._mounted_support_key(key) == SUPPORT_KEY
    monkeypatch.setenv('MIRROR_STATE', str(tmp_path))
    monkeypatch.setenv('MIRROR_CONTROL', 'http://control.invalid')
    monkeypatch.setenv('MIRROR_CONTROL_KEY', KEY)
    monkeypatch.delenv('MIRROR_SUPPORT_DOWNLOAD', raising=False)
    monkeypatch.delenv('MIRROR_PUBLIC_BENEFIT', raising=False)
    enabled = config.load_settings()
    assert enabled.support_download_enabled and enabled.support_download_operator_key == SUPPORT_KEY
    monkeypatch.setenv('MIRROR_SUPPORT_DOWNLOAD', '0')
    disabled = config.load_settings()
    assert not disabled.support_download_enabled and not disabled.support_download_operator_key
    alias = tmp_path / 'alias'
    alias.symlink_to(key)
    assert config._mounted_support_key(alias) == ''
