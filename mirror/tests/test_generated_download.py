"""Generated artifacts inherit ownership from the authorized interpreter request."""
import json

import pytest

from mirror import generated_files
from tests.conftest import ACCOUNT, as_seat
from tests.final_harness import Upstream, setup


@pytest.mark.parametrize('mode', ['redirect', 'bytes', 'unrecognized', 'other-seat'])
async def test_conversation_library_download_is_inherited_without_opening_library(monkeypatch, mode):
    pool, client, calls, replies = setup(monkeypatch, managed_sessions=True)
    book = pool.ledger(ACCOUNT)
    book.claim('owned-chat', 'A')
    route = '/backend-api/conversation/owned-chat/interpreter/download'
    destination = '/backend-api/files/library/files/libfile_evidence/download_redirect'
    storage = '/backend-api/estuary/content?id=file_generated&sig=fixture'
    replies[route] = Upstream(json.dumps({'status': 'success',
        'download_url': 'https://chatgpt.com' + destination}).encode())
    if mode == 'bytes':
        replies[destination] = Upstream(b'PPTX_FIXTURE', 'application/octet-stream')
    else:
        location = ('https://foreign.invalid/file' if mode == 'unrecognized'
                    else 'https://chatgpt.com' + storage)
        replies[destination] = Upstream(b'', status=302, headers=[('location', location)])
    if mode == 'other-seat':
        book.claim('file_generated', 'B')
    replies['/backend-api/estuary/content'] = Upstream(b'PPTX_FIXTURE', 'application/octet-stream')
    async with client:
        try:
            assert (await client.get(destination, headers=as_seat('A'))).status_code == 403
            descriptor = await client.get(route, headers=as_seat('A'))
            assert descriptor.status_code == 200
            assert descriptor.json()['download_url'].endswith(destination)
            count = len(calls)
            assert (await client.get(destination, headers=as_seat('B'))).status_code == 403
            assert (await client.get(destination + '?id=other', headers=as_seat('A'))).status_code == 403
            assert (await client.get('/library', headers=as_seat('A'))).status_code == 403
            assert len(calls) == count
            name, value = as_seat('A')['Cookie'].split('=', 1)
            client.cookies.set(name, value, domain='mirror.test')
            result = await client.get(destination, follow_redirects=True)
            assert result.status_code == {'unrecognized': 502, 'other-seat': 403}.get(mode, 200)
            if result.status_code == 200:
                assert result.content == b'PPTX_FIXTURE'
                assert (await client.get(storage, headers=as_seat('B'))).status_code == 403
        finally:
            await pool.aclose()


@pytest.mark.parametrize('filename,mime,content', [
    ('diagnostic.pptx', 'application/vnd.openxmlformats-officedocument.presentationml.presentation', b'PPTX_FIXTURE'),
    ('diagnostic.docx', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document', b'DOCX_FIXTURE'),
    ('diagnostic.pdf', 'application/pdf', b'%PDF-fixture'),
    ('diagnostic.html', 'text/html', b'<html>fixture</html>'),
    ('diagnostic.png', 'image/png', b'PNG_FIXTURE'),
    ('diagnostic.xlsx', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', b'XLSX_FIXTURE'),
    ('diagnostic.zip', 'application/zip', b'ZIP_FIXTURE'),
    ('diagnostic.txt', 'text/plain', b'TXT_FIXTURE'),
])
async def test_generated_file_descriptor_claims_before_signed_content(monkeypatch, filename, mime, content):
    pool, client, calls, replies = setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned-chat', 'A')
    route = '/backend-api/conversation/owned-chat/interpreter/download'
    replies[route] = Upstream(json.dumps({'status': 'success', 'download_url':
        'https://chatgpt.com/backend-api/estuary/content?id=file_generated&sig=fixture'}).encode())
    replies['/backend-api/estuary/content'] = Upstream(content, mime)
    try:
        descriptor = await client.get(route + f'?message_id=message&sandbox_path=/mnt/data/{filename}', headers=as_seat('A'))
        assert descriptor.status_code == 200
        url = descriptor.json()['download_url']
        download = await client.get(url, headers=as_seat('A'))
        assert download.status_code == 200
        assert download.content == content
        assert download.headers['content-type'].startswith(mime)
        count = len(calls)
        assert (await client.get(url, headers=as_seat('B'))).status_code == 403
        assert (await client.get(route, headers=as_seat('B'))).status_code == 403
        assert len(calls) == count
    finally:
        await client.aclose()
        await pool.aclose()


@pytest.mark.parametrize('url', [
    'https://foreign.invalid/backend-api/estuary/content?id=file_generated',
    'http://mirror.test/backend-api/estuary/content?id=file_generated&id=file_other',
    'http://mirror.test/backend-api/estuary/content?id=file_generated#fragment',
    'http://user@mirror.test/backend-api/estuary/content?id=file_generated',
    'http://mirror.test/backend-api/other?id=file_generated',
    'http://mirror.test/backend-api/estuary/content?id=',
    'http://mirror.test/backend-api/estuary/content?id=conversation',
])
async def test_untrusted_descriptor_does_not_grant_file(monkeypatch, url):
    pool, client, calls, replies = setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned-chat', 'A')
    route = '/backend-api/conversation/owned-chat/interpreter/download'
    replies[route] = Upstream(json.dumps({'status': 'success', 'download_url': url}).encode())
    try:
        await client.get(route, headers=as_seat('A'))
        assert not pool.ledger(ACCOUNT).owns('file_generated', 'A')
    finally:
        await client.aclose()
        await pool.aclose()


@pytest.mark.parametrize('route,status', [
    ('/backend-api/conversation/owned-chat/interpreter/download', 400),
    ('/backend-api/conversation/owned-chat/interpreter/download', 500),
    ('/backend-api/conversation/owned-chat', 200),
    ('/backend-api/conversation/owned-chat/interpreter/download/extra', 200),
])
async def test_only_successful_exact_download_descriptor_can_claim(monkeypatch, route, status):
    pool, client, calls, replies = setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned-chat', 'A')
    replies[route] = Upstream(json.dumps({'status': 'success', 'download_url':
        'https://chatgpt.com/backend-api/estuary/content?id=file_generated'}).encode(), status=status)
    try:
        await client.get(route, headers=as_seat('A'))
        assert not pool.ledger(ACCOUNT).owns('file_generated', 'A')
    finally:
        await client.aclose()
        await pool.aclose()


async def test_descriptor_cannot_steal_already_owned_file(monkeypatch):
    pool, client, calls, replies = setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned-chat', 'A')
    pool.ledger(ACCOUNT).claim('file_foreign', 'B')
    route = '/backend-api/conversation/owned-chat/interpreter/download'
    replies[route] = Upstream(json.dumps({'status': 'success', 'download_url':
        'https://chatgpt.com/backend-api/estuary/content?id=file_foreign'}).encode())
    try:
        descriptor = await client.get(route, headers=as_seat('A'))
        assert (await client.get(descriptor.json()['download_url'], headers=as_seat('A'))).status_code == 403
        assert pool.ledger(ACCOUNT).owns('file_foreign', 'B')
    finally:
        await client.aclose()
        await pool.aclose()


async def test_error_payload_at_http_200_does_not_grant(monkeypatch):
    pool, client, calls, replies = setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned-chat', 'A')
    route = '/backend-api/conversation/owned-chat/interpreter/download'
    replies[route] = Upstream(json.dumps({'status': 'error', 'download_url':
        'https://chatgpt.com/backend-api/estuary/content?id=file_generated'}).encode())
    try:
        await client.get(route, headers=as_seat('A'))
        assert not pool.ledger(ACCOUNT).owns('file_generated', 'A')
    finally:
        await client.aclose()
        await pool.aclose()


async def test_estuary_text_attachment_is_exact_bytes_not_rewritten(monkeypatch):
    pool, client, calls, replies = setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('file_text', 'A')
    body = b'DOWNLOAD_DIAGNOSTIC_OK\nhttps://chatgpt.com/\n\xff\x00'
    replies['/backend-api/estuary/content'] = Upstream(body, 'text/plain', headers=[
        ('content-disposition', 'attachment; filename="diagnostic.txt"'),
        ('content-length', '9000'), ('content-encoding', 'gzip')])
    try:
        response = await client.get('/backend-api/estuary/content?id=file_text', headers=as_seat('A'))
        assert response.status_code == 200
        assert response.content == body
        assert response.headers['content-disposition'] == 'attachment; filename="diagnostic.txt"'
        assert response.headers['content-type'] == 'text/plain'
        assert 'content-encoding' not in response.headers
        assert 'content-length' not in response.headers
    finally:
        await client.aclose()
        await pool.aclose()


@pytest.mark.parametrize('schema', ['mapping', 'messages'])
async def test_history_generated_file_card_claims_for_its_seat(monkeypatch, schema):
    """A completed assistant/tool file card is proof for the conversation's seat."""
    pool, client, calls, replies = setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned-chat', 'A')
    card = {'author': {'role': 'tool', 'name': 'python'},
            'status': 'finished_successfully',
            'content': {'content_type': 'multimodal_text', 'parts': [
                {'content_type': 'file_asset_pointer',
                 'asset_pointer': 'sediment://file_generated',
                 'name': 'smart-room-v3.0.html'}]},
            'metadata': {'attachments': [{'id': 'file_generated'}]}}
    history = {'conversation_id': 'owned-chat'}
    if schema == 'mapping':
        history['mapping'] = {'node': {'message': card}}
    else:
        history['messages'] = [card]
    replies['/backend-api/conversation/owned-chat'] = Upstream(json.dumps(history).encode())
    replies['/backend-api/files/download/file_generated'] = Upstream(b'{}')
    replies['/backend-api/files/file_generated/simple'] = Upstream(b'{"id":"file_generated"}')
    try:
        assert (await client.get('/backend-api/conversation/owned-chat',
                                 headers=as_seat('A'))).status_code == 200
        assert pool.ledger(ACCOUNT).owns('file_generated', 'A')
        assert (await client.get('/backend-api/files/download/file_generated',
                                 headers=as_seat('A'))).status_code == 200
        assert (await client.get('/backend-api/files/file_generated/simple',
                                 headers=as_seat('A'))).status_code == 200
        before = len(calls)
        assert (await client.get('/backend-api/files/download/file_generated',
                                 headers=as_seat('B'))).status_code == 403
        assert (await client.get('/backend-api/files/file_generated/simple',
                                 headers=as_seat('B'))).status_code == 403
        assert len(calls) == before
    finally:
        await client.aclose()
        await pool.aclose()


@pytest.mark.parametrize('origin', ['https://chatgpt.com', ''])
async def test_executor_zip_descriptor_delivers_bytes_only_to_owning_seat(monkeypatch, origin):
    pool, client, calls, replies = setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned-chat', 'A')
    descriptor = '/backend-api/conversation/owned-chat/interpreter/download'
    executor = '/backend-api/conversation/owned-chat/executor/file'
    query = '?message_id=tool-message&sandbox_path=%2Fmnt%2Fdata%2Ffixture.zip'
    payload = b'PK\x03\x04\xff\x00fixture'
    replies[descriptor] = lambda: Upstream(json.dumps({
        'status': 'success', 'download_url': origin + executor + query,
    }).encode())
    replies[executor] = lambda: Upstream(payload, 'application/zip', headers=[
        ('content-disposition', 'attachment; filename="fixture.zip"')])
    try:
        assert (await client.get(executor + query, headers=as_seat('A'))).status_code == 403
        response = await client.get(descriptor + query, headers=as_seat('A'))
        assert response.status_code == 200
        link = response.json()['download_url']
        for _ in range(2):
            downloaded = await client.get(link, headers=as_seat('A'))
            assert downloaded.status_code == 200
            assert downloaded.content == payload
            assert downloaded.headers['content-disposition'] == 'attachment; filename="fixture.zip"'
            assert downloaded.headers['x-content-type-options'] == 'nosniff'
            assert 'no-store' in downloaded.headers['cache-control']
        before = len(calls)
        assert (await client.get(link, headers=as_seat('B'))).status_code == 403
        assert (await client.get(link.replace('fixture.zip', 'other.zip'),
                                 headers=as_seat('A'))).status_code == 403
        assert (await client.get(link + '&message_id=another', headers=as_seat('A'))).status_code == 403
        assert len(calls) == before
    finally:
        await client.aclose()
        await pool.aclose()


@pytest.mark.parametrize('host,conversation', [('example.test', 'owned-chat'), ('chatgpt.com', 'other-chat')])
def test_executor_descriptor_cannot_authorize_foreign_target(host, conversation):
    from mirror.seats import SeatBook

    book = SeatBook('')
    book.claim('owned-chat', 'A')
    book.claim('other-chat', 'A')
    path = f'backend-api/conversation/{conversation}/executor/file'
    query = 'message_id=m1&sandbox_path=/workspace/fixture.zip'
    generated_files.observe_descriptor(
        'backend-api/conversation/owned-chat/interpreter/download', 'GET', 200,
        json.dumps({'status': 'success', 'download_url': f'https://{host}/{path}?{query}'}).encode(),
        'https://chatgpt.com', book, 'A')
    assert not book.owns(generated_files.executor_resource(path, query), 'A')


@pytest.mark.parametrize('suffix', ['', '/resume'])
async def test_completed_live_file_card_downloads_before_history(monkeypatch, suffix):
    pool, client, calls, replies = setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned-chat', 'A')
    pool.ledger(ACCOUNT).claim('file_foreign', 'B')
    path = '/backend-api/f/conversation' + suffix
    message = {'author': {'role': 'tool'}, 'status': 'finished_successfully',
               'content': {'content_type': 'multimodal_text', 'parts': [
                   {'content_type': 'file_asset_pointer', 'asset_pointer': 'sediment://file_live'},
                   {'content_type': 'file_asset_pointer', 'asset_pointer': 'sediment://file_foreign'},
                   'file_prose']}}
    frame = {'p': '', 'o': 'add', 'v': {'conversation_id': 'owned-chat', 'message': message}}
    replies[path] = Upstream(b'data: ' + json.dumps(frame).encode() + b'\n\ndata: [DONE]\n\n',
                             'text/event-stream')
    preview = '/backend-api/files/file_live/simple'
    download = '/backend-api/files/download/file_live'
    payload = b'FILE_BYTES\x00\xff'
    replies[preview] = lambda: Upstream(b'{"id":"file_live"}')
    replies[download] = lambda: Upstream(payload, 'application/octet-stream', headers=[
        ('content-disposition', 'attachment; filename="test.bin"')])
    try:
        assert (await client.get(download, headers=as_seat('A'))).status_code == 403
        sent = await client.post(path, headers=as_seat('A'),
                                 json={'conversation_id': 'owned-chat', 'messages': []})
        assert sent.status_code == 200
        assert (await client.get(preview, headers=as_seat('A'))).status_code == 200
        for _ in range(2):
            response = await client.get(download, headers=as_seat('A'))
            assert response.status_code == 200
            assert response.content == payload
            assert response.headers['content-disposition'].startswith('attachment')
        before = len(calls)
        assert (await client.get(download, headers=as_seat('B'))).status_code == 403
        for file_id in ('file_foreign', 'file_prose'):
            assert (await client.get('/backend-api/files/download/' + file_id,
                                     headers=as_seat('A'))).status_code == 403
        assert len(calls) == before
    finally:
        await client.aclose()
        await pool.aclose()


@pytest.mark.parametrize('parent,role,status,op', [
    ('foreign-chat', 'tool', 'finished_successfully', 'add'),
    ('owned-chat', 'user', 'finished_successfully', 'add'),
    ('owned-chat', 'tool', 'in_progress', 'add'),
    ('owned-chat', 'tool', 'finished_successfully', 'replace'),
])
async def test_live_file_card_without_owned_completed_root_is_not_claimed(parent, role, status, op):
    from mirror.seats import SeatBook
    book = SeatBook('')
    book.claim('owned-chat', 'A')
    book.claim('foreign-chat', 'B')
    event = {'p': '', 'o': op, 'v': {'conversation_id': parent, 'message': {
        'author': {'role': role}, 'status': status,
        'content': {'content_type': 'multimodal_text', 'parts': [
            {'content_type': 'file_asset_pointer', 'asset_pointer': 'sediment://file_card'}]}}}}
    raw = b'data: ' + json.dumps(event).encode() + b'\n\n'

    async def chunks():
        yield raw

    assert [chunk async for chunk in generated_files.observe_images_stream(chunks(), book, 'A')] == [raw]
    assert not book.owns('file_card', 'A')


def test_history_structured_bare_ids_in_attachments_and_metadata_are_claimed():
    """Bare ids are accepted where the protocol stores resources, not in text."""
    from mirror.seats import SeatBook
    book = SeatBook('')
    book.claim('owned-chat', 'A')
    message = {'author': {'role': 'assistant', 'name': 'python'},
               'status': 'finished_successfully',
               'content': {'content_type': 'text', 'parts': ['done']},
               'metadata': {'attachments': [{'id': 'file_attachment'}],
                            'results': [{'file_id': 'file_metadata'}]}}
    generated_files.observe_files_history(book, 'A', {
        'conversation_id': 'owned-chat', 'mapping': {'n': {'message': message}}})
    assert book.owns('file_attachment', 'A')
    assert book.owns('file_metadata', 'A')


@pytest.mark.parametrize('message,not_owned', [
    ({'author': {'role': 'user'}, 'status': 'finished_successfully',
      'metadata': {'attachments': [{'id': 'file_user'}]}}, 'file_user'),
    ({'author': {'role': 'tool', 'name': 'python'}, 'status': 'failed',
      'metadata': {'attachments': [{'id': 'file_failed'}]}}, 'file_failed'),
    ({'author': {'role': 'tool', 'name': 'python'}, 'status': 'finished_successfully',
      'content': {'content_type': 'multimodal_text', 'parts': [
          {'content_type': 'file_asset_pointer',
           'asset_pointer': 'sediment://file_malformed/extra'}]}}, 'file_malformed'),
    ({'author': {'role': 'assistant'}, 'status': 'finished_successfully',
      'content': {'content_type': 'text',
                  'parts': ['the generated file is file_prose, download it']}}, 'file_prose'),
    ({'author': {'role': 'assistant'}, 'status': 'finished_successfully',
      'content': {'content_type': 'execution_output', 'text': 'file_prose'}}, 'file_prose'),
])
def test_untrusted_history_file_reference_is_not_claimed(message, not_owned):
    from mirror.seats import SeatBook
    book = SeatBook('')
    book.claim('owned-chat', 'A')
    generated_files.observe_files_history(book, 'A', {
        'conversation_id': 'owned-chat', 'mapping': {'n': {'message': message}}})
    assert not book.owns(not_owned, 'A')


@pytest.mark.parametrize('public', [False, True])
async def test_generated_attachment_real_curl_stream_lifetime(monkeypatch, public):
    """Real socket -> curl_cffi -> Upstream -> OwnedStream -> socket.

    Unlike final_harness, the transport registers its real response with
    request_resources and retains the Gate until all delayed bytes are sent.
    """
    import asyncio
    import time

    import httpx
    from fastapi import FastAPI
    from fastapi.responses import StreamingResponse
    from mirror.config import Settings
    from mirror.upstream import Gate

    from mirror import app, seats
    from tests.conftest import _serve, make_pool

    upstream = FastAPI()
    @upstream.get('/backend-api/estuary/content')
    async def content():
        async def body():
            yield b'DOWNLOAD_'
            await asyncio.sleep(.02)
            yield b'DIAGNOSTIC_OK'
        return StreamingResponse(body(), media_type='text/plain', headers={
            'content-disposition': 'attachment; filename="diagnostic.txt"'})

    async def prime(self): pass
    async def access(self): return ''
    monkeypatch.setattr(Gate, 'prime', prime)
    monkeypatch.setattr(Gate, 'access_token', access)
    async with _serve(upstream) as (origin, _):
        pool = make_pool(Settings(upstream_origin=origin, proxy=None, cookies={},
            user_agent='Synthetic', originator='', managed_sessions=public))
        book = pool.ledger(ACCOUNT)
        book.bind('A', 'b-1')
        book.scoped('A', 'b-1').claim('file_text', 'A')
        token, _ = seats.issue_pass(seats.pass_key(''), ACCOUNT, 'A', time.time()+300,
                                    binding_id='b-1', grant_id='test-grant')
        async with _serve(app.create_app(pool)) as (mirror, _):
            async with httpx.AsyncClient(trust_env=False) as client:
                response = await client.get(mirror+'/backend-api/estuary/content?id=file_text',
                    headers={'cookie': seats.COOKIE+'='+token})
                assert response.status_code == 200, response.text[:500]
                assert response.content == b'DOWNLOAD_DIAGNOSTIC_OK'
                assert response.headers['content-disposition'].startswith('attachment')
