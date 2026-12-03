"""Generated image ownership comes from tool output, never arbitrary user text."""
import json

import pytest

from mirror import generated_files
from tests.conftest import ACCOUNT, as_seat
from tests.final_harness import Upstream, setup


def image_message(role='tool', pointer='sediment://file_generated'):
    return {'author': {'role': role}, 'status': 'finished_successfully',
            'content': {'content_type': 'multimodal_text', 'parts': [
                {'content_type': 'image_asset_pointer', 'asset_pointer': pointer}]}}


async def test_owned_history_image_becomes_readable_but_other_visitor_denied(monkeypatch):
    pool, client, calls, replies = setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned-chat', 'A')
    replies['/backend-api/conversation/owned-chat'] = Upstream(json.dumps({
        'conversation_id': 'owned-chat', 'mapping': {'node': {'message': image_message()}}}).encode())
    replies['/backend-api/files/download/file_generated'] = Upstream(b'{}')
    replies['/backend-api/estuary/content'] = Upstream(b'synthetic-image-bytes', 'image/png')
    try:
        assert (await client.get('/backend-api/conversation/owned-chat', headers=as_seat('A'))).status_code == 200
        assert (await client.get('/backend-api/files/download/file_generated', headers=as_seat('A'))).status_code == 200
        before = len(calls)
        assert (await client.get('/backend-api/files/download/file_generated', headers=as_seat('B'))).status_code == 403
        assert len(calls) == before
        signed = '/backend-api/estuary/content?id=file_generated&sig=synthetic'
        assert (await client.get(signed, headers=as_seat('A'))).content == b'synthetic-image-bytes'
        before = len(calls)
        assert (await client.get(signed, headers=as_seat('B'))).status_code == 403
        assert len(calls) == before
    finally:
        await client.aclose()
        await pool.aclose()


@pytest.mark.parametrize('role,pointer,parent', [
    ('user', 'sediment://file_generated', 'owned-chat'),
    ('tool', 'https://foreign/file_generated', 'owned-chat'),
    ('tool', 'sediment://file_generated', 'foreign-chat'),
    ('tool', 'sediment://file_generated/path', 'owned-chat'),
])
def test_untrusted_image_history_cannot_grant(role, pointer, parent):
    from mirror.seats import SeatBook
    book = SeatBook('')
    book.claim('owned-chat', 'A')
    generated_files.observe_images_history(book, 'A', {'conversation_id': parent,
        'mapping': {'n': {'message': image_message(role, pointer)}}})
    assert not book.owns('file_generated', 'A')


@pytest.mark.parametrize('wrapped', [False, True])
async def test_successful_send_tool_image_claims_before_download(monkeypatch, wrapped):
    pool, client, calls, replies = setup(monkeypatch)
    event = {'conversation_id': 'owned-chat', 'message': image_message()}
    if wrapped:
        event = {'p': '', 'o': 'add', 'v': event, 'c': 1}
    replies['/backend-api/f/conversation'] = Upstream(
        b'data: ' + json.dumps(event).encode() + b'\n\ndata: [DONE]\n\n', 'text/event-stream')
    try:
        sent = await client.post('/backend-api/f/conversation', headers=as_seat('A'), json={'messages': []})
        assert sent.status_code == 200
        assert pool.ledger(ACCOUNT).owns('file_generated', 'A')
        assert (await client.get('/backend-api/files/download/file_generated', headers=as_seat('A'))).status_code == 200
        assert (await client.get('/backend-api/files/download/file_generated', headers=as_seat('B'))).status_code == 403
    finally:
        await client.aclose()
        await pool.aclose()


async def test_stream_split_and_no_stealing_or_text_claims():
    from mirror.seats import SeatBook
    book = SeatBook('')
    book.claim('owned-chat', 'A')
    book.claim('file_foreign', 'B')
    events = [{'p': '', 'o': 'add', 'v': {'conversation_id': 'owned-chat',
               'message': image_message(pointer=p)}} for p in
              ('sediment://file_generated', 'sediment://file_foreign')]
    events += [{'p': '/message/content/parts/0', 'o': 'append', 'v':
                json.dumps(image_message(pointer='sediment://file_forged'))}]
    raw = b''.join(b'data: '+json.dumps(e).encode()+b'\r\n\r\n' for e in events)
    async def chunks():
        for i in range(0, len(raw), 7):
            yield raw[i:i+7]
    assert b''.join([c async for c in generated_files.observe_images_stream(chunks(), book, 'A')]) == raw
    assert book.owns('file_generated', 'A')
    assert book.owns('file_foreign', 'B')
    assert not book.owns('file_forged', 'A')


@pytest.mark.parametrize('status', [400, 500])
async def test_error_send_cannot_grant_images(monkeypatch, status):
    pool, client, calls, replies = setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned-chat', 'A')
    event = {'conversation_id': 'owned-chat', 'message': image_message()}
    replies['/backend-api/f/conversation'] = Upstream(
        b'data: ' + json.dumps(event).encode() + b'\n\n', 'text/event-stream', status=status)
    try:
        await client.post('/backend-api/f/conversation', headers=as_seat('A'), json={'messages': []})
        assert not pool.ledger(ACCOUNT).owns('file_generated', 'A')
    finally:
        await client.aclose()
        await pool.aclose()


def test_incomplete_or_failed_tool_is_not_image_ownership():
    from mirror.seats import SeatBook
    book = SeatBook('')
    book.claim('owned-chat', 'A')
    for status in ('in_progress', 'failed', None):
        message = image_message()
        message['status'] = status
        generated_files.observe_image_message(book, 'A', 'owned-chat', message)
    assert not book.owns('file_generated', 'A')


@pytest.mark.parametrize('separator', [b'\n\n', b'\r\n\r\n'])
@pytest.mark.parametrize('chunk_size', [1_200_000, 8191])
async def test_oversize_image_frame_is_unclaimed_but_stream_recovers(separator, chunk_size):
    from mirror.seats import SeatBook
    book = SeatBook('')
    book.claim('owned-chat', 'A')
    huge = {'conversation_id': 'owned-chat', 'message': image_message(pointer='sediment://file_oversize'),
            'padding': 'x' * (1024 * 1024)}
    normal = {'conversation_id': 'owned-chat', 'message': image_message()}
    first = b'data: ' + json.dumps(huge).encode()
    second = b'data: ' + json.dumps(normal).encode() + separator
    # Split every byte of the separator, including CRLF/CRLF, then recover.
    chunks_in = [first[i:i + chunk_size] for i in range(0, len(first), chunk_size)]
    chunks_in += [bytes([byte]) for byte in separator] + [second]
    async def chunks():
        for chunk in chunks_in:
            yield chunk
    output = [c async for c in generated_files.observe_images_stream(chunks(), book, 'A')]
    assert output == chunks_in
    assert not book.owns('file_oversize', 'A')
    assert book.owns('file_generated', 'A')
    assert not book.owns('file_generated', 'B')


async def test_resumed_generation_claims_image_of_owned_conversation(monkeypatch):
    pool, client, calls, replies = setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned-chat', 'A')
    event = {'p': '', 'o': 'add', 'v': {
        'conversation_id': 'owned-chat', 'message': image_message()}}
    path = '/backend-api/f/conversation/resume'
    replies[path] = Upstream(b'data: ' + json.dumps(event).encode() + b'\n\ndata: [DONE]\n\n', 'text/event-stream')
    try:
        result = await client.post(path, headers=as_seat('A'), json={'conversation_id':'owned-chat'})
        assert result.status_code == 200
        assert pool.ledger(ACCOUNT).owns('file_generated', 'A')
        assert (await client.get('/backend-api/files/download/file_generated', headers=as_seat('A'))).status_code == 200
        before = len(calls)
        assert (await client.get('/backend-api/files/download/file_generated', headers=as_seat('B'))).status_code == 403
        assert len(calls) == before
    finally:
        await client.aclose()
        await pool.aclose()


@pytest.mark.parametrize('status,request_parent,event_parent', [
    (500, 'owned-chat', 'owned-chat'),
    (200, 'foreign-chat', 'foreign-chat'),
    (200, 'owned-chat', 'foreign-chat'),
])
async def test_resume_image_cannot_gain_foreign_or_failed_ownership(monkeypatch, status, request_parent, event_parent):
    pool, client, calls, replies = setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned-chat', 'A')
    pool.ledger(ACCOUNT).claim('foreign-chat', 'B')
    event = {'conversation_id': event_parent, 'message': image_message()}
    path = '/backend-api/f/conversation/resume'
    replies[path] = Upstream(b'data: ' + json.dumps(event).encode() + b'\n\n', 'text/event-stream', status=status)
    try:
        await client.post(path, headers=as_seat('A'), json={'conversation_id':request_parent})
        assert not pool.ledger(ACCOUNT).owns('file_generated', 'A')
        if request_parent == 'foreign-chat':
            assert not calls
    finally:
        await client.aclose()
        await pool.aclose()


async def test_messages_history_claims_generated_image(monkeypatch):
    pool, client, calls, replies = setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned-chat', 'A')
    replies['/backend-api/conversation/owned-chat'] = Upstream(json.dumps({
        'conversation_id': 'owned-chat', 'messages': [image_message()]}).encode())
    try:
        result = await client.get('/backend-api/conversation/owned-chat', headers=as_seat('A'))
        assert result.status_code == 200
        assert pool.ledger(ACCOUNT).owns('file_generated', 'A')
        assert not pool.ledger(ACCOUNT).owns('file_generated', 'B')
    finally:
        await client.aclose()
        await pool.aclose()


@pytest.mark.parametrize('role,parent,status', [('user','owned-chat','finished_successfully'),
    ('tool','foreign-chat','finished_successfully'), ('tool','owned-chat','in_progress')])
def test_messages_history_keeps_same_ownership_boundary(role,parent,status):
    from mirror.seats import SeatBook
    book=SeatBook('')
    book.claim('owned-chat','A')
    message=image_message(role=role)
    message['status']=status
    generated_files.observe_images_history(book,'A', {'conversation_id':parent,
        'sectioned_conversation':None,'messages':[message]})
    assert not book.owns('file_generated','A')


def python_image_message(pointer='sediment://file_python_plot'):
    return {'author':{'role':'tool','name':'python'},'status':'finished_successfully',
        'content':{'content_type':'execution_output','text':'<<ImageDisplayed>>'},
        'metadata':{'aggregate_result':{'status':'success','messages':[
            {'message_type':'image','sender':'server','image_url':pointer,'width':1000,'height':400}]}}}


async def test_python_execution_image_history_is_readable_only_by_its_owner(monkeypatch):
    pool,client,calls,replies=setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned-chat','A')
    replies['/backend-api/conversations/owned-chat']=Upstream(json.dumps({
        'conversation_id':'owned-chat','messages':[python_image_message()]}).encode())
    try:
        assert (await client.get('/backend-api/conversations/owned-chat',headers=as_seat('A'))).status_code==200
        assert (await client.get('/backend-api/files/download/file_python_plot',headers=as_seat('A'))).status_code==200
        before=len(calls)
        assert (await client.get('/backend-api/files/download/file_python_plot',headers=as_seat('B'))).status_code==403
        assert len(calls)==before
    finally:
        await client.aclose();await pool.aclose()


async def test_python_execution_image_stream_claims_without_changing_bytes():
    from mirror.seats import SeatBook
    book=SeatBook('');book.claim('owned-chat','A')
    event={'p':'','o':'add','v':{'conversation_id':'owned-chat','message':python_image_message()}}
    raw=b'data: '+json.dumps(event).encode()+b'\n\n'
    async def chunks():
        for i in range(0,len(raw),11):yield raw[i:i+11]
    result=b''.join([c async for c in generated_files.observe_images_stream(chunks(),book,'A')])
    assert result==raw and book.owns('file_python_plot','A')


@pytest.mark.parametrize('case',['user','foreign','failed','incomplete','text','external','wrong_tool','wrong_sender','other_owner'])
def test_python_execution_image_rejects_untrusted_evidence(case):
    from mirror.seats import SeatBook
    book=SeatBook('');book.claim('owned-chat','A');parent='owned-chat';message=python_image_message()
    if case=='user':message['author']['role']='user'
    elif case=='foreign':parent='foreign-chat'
    elif case=='failed':message['metadata']['aggregate_result']['status']='error'
    elif case=='incomplete':message['status']='in_progress'
    elif case=='text':message['content']['content_type']='text'
    elif case=='external':message['metadata']['aggregate_result']['messages'][0]['image_url']='https://evil/file_python_plot'
    elif case=='wrong_tool':message['author']['name']='unrecognized'
    elif case=='wrong_sender':message['metadata']['aggregate_result']['messages'][0]['sender']='client'
    elif case=='other_owner':book.claim('file_python_plot','B')
    generated_files.observe_image_message(book,'A',parent,message)
    assert not book.owns('file_python_plot','A')


async def test_live_image_preview_is_owned_before_tool_finishes():
    """Browser fetches a delivered image while the tool still finishes its turn."""
    from mirror.seats import SeatBook
    book = SeatBook('')
    book.claim('owned-chat', 'A')
    message = image_message()
    message['status'] = 'in_progress'
    raw = b'data: ' + json.dumps({'conversation_id': 'owned-chat', 'message': message}).encode() + b'\n\n'
    async def source():
        yield raw
        assert book.owns('file_generated', 'A')
        assert not book.owns('file_generated', 'B')
    received = []
    async for chunk in generated_files.observe_images_stream(source(), book, 'A'):
        received.append(chunk)
        assert book.owns('file_generated', 'A')
    assert b''.join(received) == raw


@pytest.mark.parametrize('role,status,parent', [
    ('user', 'in_progress', 'owned-chat'),
    ('assistant', 'in_progress', 'owned-chat'),
    ('tool', 'failed', 'owned-chat'),
    ('tool', None, 'owned-chat'),
    ('tool', 'in_progress', 'foreign-chat'),
])
async def test_live_preview_keeps_trusted_tool_and_parent_boundary(role, status, parent):
    from mirror.seats import SeatBook
    book = SeatBook('')
    book.claim('owned-chat', 'A')
    message = image_message(role=role)
    message['status'] = status
    raw = b'data: ' + json.dumps({'conversation_id': parent, 'message': message}).encode() + b'\n\n'
    async def source():
        yield raw
    assert b''.join([chunk async for chunk in generated_files.observe_images_stream(source(), book, 'A')]) == raw
    assert not book.owns('file_generated', 'A')
