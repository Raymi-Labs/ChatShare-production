from mirror import tab_binding
"""PB12: public mode removes visitor quota, retains account admission protocol."""
from dataclasses import replace
from mirror.config import Settings
from mirror import public_tasks


def test_public_task_classification_excludes_polling_and_counts_work():
    assert public_tasks.kind('backend-api/f/conversation','POST',b'{}') == 'chat'
    # A prompt mentioning a connector is not evidence of a running research job.
    assert public_tasks.kind('backend-api/f/conversation','POST',b'connector_openai_deep_research') == 'chat'
    assert public_tasks.kind('backend-api/files','POST',b'{}') == 'upload'
    for path in ('backend-api/conversations','backend-api/ecosystem/call_mcp','backend-api/me'):
        assert public_tasks.kind(path,'GET',b'') is None


async def test_disconnected_consumer_does_not_cancel_upstream_job():
    import asyncio
    ended=asyncio.Event()
    async def source():
        yield b'first'
        await asyncio.sleep(.01)
        yield b'data: [DONE]\n\n'
        ended.set()
    stream=public_tasks.DetachedStream(source())
    iterator=stream.__aiter__()
    assert await anext(iterator) == b'first'
    await iterator.aclose()
    await asyncio.wait_for(ended.wait(),1)
    await stream.task


async def test_stream_resources_live_until_detached_producer_finishes():
    import asyncio
    from mirror.lifetime import Resources
    resources=Resources()
    closed=[]
    resources.releases.append(lambda:closed.append(True))
    release=resources.retain()
    await resources.close()
    assert closed == []
    await release()
    assert closed == [True]
    await release()
    assert closed == [True]


async def test_public_real_proxy_path_starts_and_completes_task(monkeypatch):
    from tests.final_harness import setup, Upstream
    from tests.conftest import as_seat
    from mirror import app
    pool, client, _, replies = setup(monkeypatch)
    pool.template = replace(pool.template, managed_sessions=True, quota_off='all')
    events=[]
    async def start(self, who, task_id, task_kind):
        events.append(('start',task_kind))
        return 'lease'
    def finish(self, lease, task, state):
        events.append(('finish',state))
    monkeypatch.setattr(public_tasks.TaskClient,'start',start)
    monkeypatch.setattr(public_tasks.TaskClient,'finish',finish)
    # A real protocol fake, not a production authority: only the task seam is substituted.
    original=pool._sync
    class Sync:
        async def authorize(self,who): return True
        async def hydrate(self,account):return dict(owned={},released={},bindings={'A':'b-1'},counters=[])
        async def aclose(self):pass
        def claim(self,*args):pass
        def outcome(self,*args):pass
        def usage(self,*args):pass
        def _put(self,*args):pass
    pool._sync=Sync()
    from mirror import seats
    from tests.conftest import ACCOUNT
    KEY = ""
    import time
    token,_=seats.issue_pass(seats.pass_key(KEY),ACCOUNT,'A',time.time()+300,binding_id='b-1',grant_id='test-grant')
    replies['/'+app.SEND_PATH]=Upstream(
        b'data: {"conversation_id":"c","message":{"id":"m","author":{"role":"assistant"},"end_turn":true,"status":"finished_successfully"}}\n\ndata: [DONE]\n\n',
        'text/event-stream')
    try:
        result=await client.post('/'+app.SEND_PATH,json={},headers={'cookie':seats.COOKIE+'='+token, tab_binding.HEADER: tab_binding.binding(seats.pass_key(''), seats.read_pass(seats.pass_key(''), token))})
        assert result.status_code==200
        assert events==[('start','chat'),('finish','completed')]
    finally:
        await client.aclose()
        await pool.aclose()


async def test_interrupted_upload_is_not_reported_completed():
    import pytest
    events = []
    async def source():
        yield b'partial'
        raise OSError('synthetic upstream reset')
    with pytest.raises(OSError):
        async for chunk in public_tasks.track(source(), kind='upload', status=200,
                                             finish=events.append):
            pass
    assert events == []  # Unknown upstream work must go to reconciliation.


async def test_clean_upload_and_rejected_chat_have_authoritative_terminal():
    async def source():
        yield b'{}'
    for kind, status, expected in [('upload', 200, 'completed'), ('chat', 429, 'failed')]:
        events = []
        async for chunk in public_tasks.track(source(), kind=kind, status=status, finish=events.append):
            pass
        assert events == [expected]


async def test_research_discovered_in_stream_does_not_finish_at_chat_done():
    import json
    from tests.test_final_research import FIXTURE
    events, observed = [], []
    async def source():
        yield ('data: '+json.dumps({'v': FIXTURE['start_frames'][0], 'c': 1})+'\n\n').encode()
        yield b'data: [DONE]\n\n'
    async for chunk in public_tasks.track(source(), kind='chat', status=200,
                                         finish=events.append, observe=lambda *x: observed.append(x)):
        pass
    assert events == []
    assert observed == [(FIXTURE['parent_id'], FIXTURE['tool_message_id'])]


def test_research_recovery_requires_durable_creation_and_exact_tool(tmp_path):
    from tests.test_final_research import bound, learn, FIXTURE
    from mirror import seats
    book, owner, _ = bound(tmp_path)
    task = {'seat': 'A', 'binding_id': 'b-1', 'conversation_id': FIXTURE['parent_id'],
            'tool_id': FIXTURE['tool_message_id']}
    assert not public_tasks.research_finished(book, task, FIXTURE['completed_history'])
    learn(owner)
    restored = seats.SeatBook(tmp_path / 'ledger.json')
    assert public_tasks.research_finished(restored, task, FIXTURE['completed_history'])
    assert not public_tasks.research_finished(restored, {**task, 'tool_id': 'other'}, FIXTURE['completed_history'])
    assert not public_tasks.research_finished(restored, {**task, 'binding_id': 'wrong'}, FIXTURE['completed_history'])


def test_reservation_upload_work_is_counted_but_polling_is_not():
    for path in ('backend-api/files/upload_reservations',
                 'backend-api/files/upload_reservations/file_reserved/claim_and_finish'):
        assert public_tasks.kind(path, 'POST', b'{}') == 'upload'
        assert public_tasks.kind(path, 'GET', b'') is None


def test_chat_recovery_requires_exact_owned_terminal_message(tmp_path):
    from mirror import public_tasks, seats
    book = seats.SeatBook(str(tmp_path / 'chat.json'))
    book.bind('pb-1', 'b-1')
    scoped = book.scoped('pb-1', 'b-1')
    scoped.claim('parent', 'pb-1')
    task = dict(seat='pb-1', binding_id='b-1', conversation_id='parent', message_id='reply')
    history = dict(conversation_id='parent', messages=[dict(id='reply',author={'role':'assistant'},
        status='finished_successfully', end_turn=True)])
    assert public_tasks.chat_finished(book, task, history)
    assert not public_tasks.chat_finished(book, {**task, 'message_id':'another'}, history)
    assert not public_tasks.chat_finished(book, {**task, 'binding_id':'b-2'}, history)
    assert not public_tasks.chat_finished(book, task, {**history, 'conversation_id':'other'})
    for change in ({'end_turn':False}, {'status':'in_progress'}, {'author':{'role':'user'}}):
        assert not public_tasks.chat_finished(book, task, {**history, 'messages':[{**history['messages'][0], **change}]})


def test_chat_reference_only_comes_from_trusted_assistant_stream():
    import json
    from mirror.public_tasks import Completion
    parser = Completion()
    def event(role):
        return ('data: '+json.dumps({'conversation_id':'parent','message':{'id':'reply','author':{'role':role}}})+'\n\n').encode()
    parser.feed(event('user'))
    assert parser.chat is None
    parser.feed(event('assistant'))
    assert parser.chat == ('parent','reply')


async def test_blob_transfer_holds_public_task_until_bytes_are_accepted(monkeypatch, tmp_path):
    import hashlib
    from tests.final_harness import setup, Upstream
    from tests.conftest import ACCOUNT
    from mirror import seats
    import time
    pool, client, calls, replies = setup(monkeypatch)
    pool.template = replace(pool.template, managed_sessions=True, quota_off='all')
    events = []
    async def start(self, who, task_id, task_kind):
        events.append(('start', task_kind))
        return 'lease'
    monkeypatch.setattr(public_tasks.TaskClient, 'start', start)
    monkeypatch.setattr(public_tasks.TaskClient, 'finish', lambda self, lease, task, state: events.append(('finish', state)))
    from mirror.public_transfers import Transfers
    journal = tmp_path / 'transfers.json'
    pool._public_transfers = Transfers(journal)
    target = 'https://blob.oaiusercontent.com/fixture'
    resource = 'upload:' + hashlib.sha256(target.encode()).hexdigest()[:48]
    class Sync:
        async def authorize(self, who): return True
        async def hydrate(self, account): return dict(owned={resource:'A@b-1'}, released={}, bindings={'A':'b-1'}, counters=[])
        async def aclose(self): pass
    pool._sync = Sync()
    token, _ = seats.issue_pass(seats.pass_key(''), ACCOUNT, 'A', time.time()+300, binding_id='b-1', grant_id='test-grant')
    class Blob(Upstream):
        async def stream(self):
            assert events == [('start', 'upload')]
            assert pool._public_transfers.rows and journal.exists()
            yield b''
    replies['/fixture'] = Blob(status=201)
    try:
        result = await client.put('/__upload/blob.oaiusercontent.com/fixture', content=b'synthetic bytes', headers={'cookie':seats.COOKIE+'='+token, tab_binding.HEADER: tab_binding.binding(seats.pass_key(''), seats.read_pass(seats.pass_key(''), token))})
        assert result.status_code == 201
        assert events == [('start', 'upload'), ('finish', 'completed')]
        assert journal.read_text() == '{}'
    finally:
        await client.aclose()
        await pool.aclose()
