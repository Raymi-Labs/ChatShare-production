"""A sandbox file belongs to its producing tool message, not always the final reply."""
import io
import json
import zipfile
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from mirror.upstream import Gate

from mirror import generated_files
from tests.conftest import ACCOUNT, as_seat
from tests.final_harness import Upstream, setup


def history(path='/mnt/data/package.zip'):
    return {'conversation_id': 'owned-chat', 'mapping': {
        'user': {'parent': None, 'message': {'id': 'user', 'author': {'role': 'user'}}},
        'tool': {'parent': 'user', 'message': {'id': 'tool',
            'author': {'role': 'tool', 'name': 'python'},
            'status': 'finished_successfully',
            'content': {'content_type': 'execution_output', 'text': repr(path)},
            'metadata': {'aggregate_result': {'status': 'success'}}}},
        'final': {'parent': 'tool', 'message': {'id': 'final',
            'author': {'role': 'assistant'}, 'content': {'content_type': 'text',
                'parts': [f'[Download](sandbox:{path})']}}},
    }}


@pytest.mark.parametrize('change', ['foreign_conversation', 'other_branch', 'previous_turn',
    'failed_tool', 'wrong_path', 'path_prefix', 'user_output', 'missing_status', 'cycle', 'unknown_tool'])
def test_context_requires_exact_successful_tool_in_own_turn(change):
    data = history()
    tool = data['mapping']['tool']['message']
    if change == 'foreign_conversation':
        data['conversation_id'] = 'foreign'
    elif change == 'other_branch':
        data['mapping']['final']['parent'] = 'user'
    elif change == 'previous_turn':
        data['mapping']['final']['parent'] = 'user'
        data['mapping']['user']['parent'] = 'tool'
    elif change == 'failed_tool':
        tool['metadata']['aggregate_result']['status'] = 'error'
    elif change == 'wrong_path':
        tool['content']['text'] = '/mnt/data/other.zip'
    elif change == 'path_prefix':
        tool['content']['text'] = '/mnt/data/package.zip.old'
    elif change == 'user_output':
        tool['author']['role'] = 'user'
    elif change == 'missing_status':
        tool.pop('status')
    elif change == 'unknown_tool':
        tool['author']['name'] = 'unverified_tool'
    elif change == 'cycle':
        data['mapping']['final']['parent'] = 'final'
    assert generated_files.producing_message(data, 'owned-chat', 'final', '/mnt/data/package.zip') is None


@pytest.mark.parametrize('status,body,query', [
    (401, b'{"detail":"Library file not found"}', 'message_id=final&sandbox_path=/mnt/data/package.zip'),
    (429, b'{"detail":"Library file not found"}', 'message_id=final&sandbox_path=/mnt/data/package.zip'),
    (404, b'{"detail":"Other error"}', 'message_id=final&sandbox_path=/mnt/data/package.zip'),
    (404, b'{"detail":"Library file not found"}', 'message_id=final&message_id=other&sandbox_path=/mnt/data/package.zip'),
    (404, b'{"detail":"Library file not found"}', 'message_id=final&sandbox_path=/mnt/data/../package.zip'),
    (404, b'{"detail":"Library file not found"}', 'message_id=final&sandbox_path=/mnt/data/package.zip&download_intent=invalid'),
    (404, b'{"detail":"Library file not found"}', 'message_id=final&sandbox_path=/mnt/data/package.zip&download_intent=true&download_intent=false'),
])
async def test_non_context_failures_do_not_read_or_retry(monkeypatch, status, body, query):
    pool, client, calls, replies = setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned-chat', 'A')
    route = '/backend-api/conversation/owned-chat/interpreter/download'
    replies[route] = Upstream(body, status=status)
    try:
        response = await client.get(route + '?' + query, headers=as_seat('A'))
        assert response.status_code == status
        assert sum(url != 'refresh' for url, _ in calls) == 1
    finally:
        await client.aclose()
        await pool.aclose()


async def test_recovery_respects_history_cooldown(monkeypatch):
    from mirror import history_cooldown
    pool, client, calls, replies = setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned-chat', 'A')
    worker = await pool.worker(ACCOUNT)
    history_cooldown.observe(worker.gate, '60')
    route = '/backend-api/conversation/owned-chat/interpreter/download'
    replies[route] = Upstream(b'{"detail":"Library file not found"}', status=404)
    try:
        response = await client.get(route + '?message_id=final&sandbox_path=/mnt/data/package.zip', headers=as_seat('A'))
        assert response.status_code == 404
        assert sum(url != 'refresh' for url, _ in calls) == 1
    finally:
        await client.aclose()
        await pool.aclose()


@pytest.mark.parametrize('intent', ['', '&download_intent=true', '&download_intent=false'])
@pytest.mark.parametrize('page_history_first', [False, True])
@pytest.mark.parametrize('tool_name', ['python', 'container.exec'])
@pytest.mark.parametrize('sandbox', ['/mnt/data/package.zip', '/workspace/shared/package.zip'])
@pytest.mark.parametrize('detail', ['Library file not found', 'File not available'])
async def test_wrong_final_context_recovers_real_zip_without_regeneration(monkeypatch, intent, page_history_first, tool_name, sandbox, detail):
    pool, client, calls, replies = setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned-chat', 'A')
    original = Gate.open
    observed = []
    route = '/backend-api/conversation/owned-chat/interpreter/download'
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w') as z:
        z.writestr('README.txt', 'download context regression')
    data = history(sandbox)
    data['mapping']['tool']['message']['author']['name'] = tool_name
    replies['/backend-api/conversation/owned-chat'] = Upstream(json.dumps(data).encode())
    replies['/backend-api/estuary/content'] = Upstream(archive.getvalue(), 'application/zip')

    async def opening(self, *, method, url, headers, body, learn=True):
        observed.append((method, url))
        if urlsplit(url).path == route:
            if parse_qs(urlsplit(url).query).get('message_id') == ['tool']:
                assert parse_qs(urlsplit(url).query)['sandbox_path'] == [sandbox]
                assert parse_qs(urlsplit(url).query).get('download_intent') == parse_qs(intent.lstrip('&')).get('download_intent')
                return Upstream(json.dumps({'status': 'success', 'download_url':
                    'https://chatgpt.com/backend-api/estuary/content?id=file_generated&sig=fixture'}).encode())
            return Upstream(json.dumps({'detail': detail}).encode(), status=404)
        return await original(self, method=method, url=url, headers=headers, body=body, learn=learn)
    monkeypatch.setattr(Gate, 'open', opening)
    try:
        if page_history_first:
            from mirror import history_cooldown
            assert (await client.get('/backend-api/conversation/owned-chat', headers=as_seat('A'))).status_code == 200
            history_cooldown.observe((await pool.worker(ACCOUNT)).gate, '60')
        query = '?message_id=final&sandbox_path=' + quote(sandbox, safe='') + intent
        descriptor = await client.get(route + query, headers=as_seat('A'))
        assert descriptor.status_code == 200
        download = await client.get(descriptor.json()['download_url'], headers=as_seat('A'))
        assert download.content == archive.getvalue()
        assert zipfile.ZipFile(io.BytesIO(download.content)).testzip() is None
        # The second click reuses only the bounded context index, not another history read.
        assert (await client.get(route + query, headers=as_seat('A'))).status_code == 200
        assert sum(urlsplit(u).path.endswith('/owned-chat') for _, u in observed) == 1
        assert all(method == 'GET' for method, _ in observed)
        count = len(observed)
        assert (await client.get(route + query, headers=as_seat('B'))).status_code == 403
        assert (await client.get(descriptor.json()['download_url'], headers=as_seat('B'))).status_code == 403
        assert len(observed) == count
    finally:
        await client.aclose()
        await pool.aclose()
