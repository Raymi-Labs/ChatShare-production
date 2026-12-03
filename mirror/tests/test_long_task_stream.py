"""Never confuse transport EOF, tool handoff, and a completed user turn."""
import json
import pytest
from mirror import app, public_tasks


def event(message):
    return ('data: ' + json.dumps({'conversation_id':'conversation', 'message':message}) + '\n\n').encode()


def message(role='assistant', recipient='all', end_turn=True, status='finished_successfully', id='answer'):
    return dict(id=id, author={'role':role}, recipient=recipient, end_turn=end_turn,
                status=status, content={'parts':['synthetic output']})


async def run(raw):
    async def source():
        for i in range(0,len(raw),7): yield raw[i:i+7]
    states=[]
    seen=b''.join([part async for part in public_tasks.track(source(), kind='chat', status=200, finish=states.append)])
    assert seen == raw
    return states


@pytest.mark.parametrize('m', [message(recipient='python',end_turn=False), message(role='tool'),
                              message(end_turn=False),message(status='in_progress')])
async def test_transport_done_cannot_finish_tool_or_unfinished_turn(m):
    assert await run(event(m)+b'data: [DONE]\n\n') == []


async def test_explicit_final_answer_finishes_once():
    assert await run(event(message())+b'data: [DONE]\n\n') == ['completed']


async def test_error_after_final_does_not_complete():
    assert await run(event(message())+b'data: {"error":"failure"}\n\ndata: [DONE]\n\n') == []


async def test_latest_tool_handoff_invalidates_previous_final():
    assert await run(event(message())+event(message(id='tool-call',recipient='python',end_turn=False))+b'data: [DONE]\n\n') == []


async def test_incomplete_eof_is_visible_to_consumer_and_source_closes():
    closed=[]; outcomes=[]; received=[]
    async def source():
        try: yield b'data: {"type":"delta","text":"partial"}\n\n'
        finally: closed.append(True)
    with pytest.raises(Exception,match='completion'):
        async for chunk in app._send_stream(source(),lambda ok,detail:outcomes.append((ok,detail)),200):
            received.append(chunk)
    assert received and closed == [True]
    assert outcomes == [(False,'stream ended without completion')]


def wire(value):
    return ('event: delta\ndata: '+json.dumps(value)+'\n\n').encode()


async def test_observed_v1_delta_patch_finishes_final_answer():
    initial={'conversation_id':'conversation','message':message(end_turn=False,status='in_progress')}
    raw=wire({'p':'','o':'add','v':initial,'c':1})
    raw+=wire({'p':'/message/content/parts/0','o':'append','v':'more'})
    raw+=wire({'v':' text'})
    raw+=wire({'p':'','o':'patch','v':[
        {'p':'/message/content/parts/0','o':'append','v':' final'},
        {'p':'/message/status','o':'replace','v':'finished_successfully'},
        {'p':'/message/end_turn','o':'replace','v':True},
        {'p':'/message/metadata','o':'append','v':{'synthetic':True}}]})
    raw+=b'data: [DONE]\n\n'
    assert await run(raw)==['completed']


def test_observed_omitted_delta_path_counts_progress_not_keepalive():
    parser=public_tasks.Completion();progress=[]
    parser.feed(wire({'p':'/message/content/parts/0','o':'append','v':'a'}),progress=progress.append)
    parser.feed(wire({'v':'b'}),progress=progress.append)
    parser.feed(b': keepalive\n\n',progress=progress.append)
    assert len(progress)==2


async def test_cancellation_closes_source_after_transport_marker():
    import asyncio
    closed=[]
    async def source():
        try:
            yield b'data: [DONE]\n\n'
            await asyncio.Event().wait()
        finally:closed.append(True)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(.02):
            async for _ in app._send_stream(source(),lambda *a:None,200):
                pass
    assert closed==[True]


def test_status_is_scoped_bounded_and_restart_is_unknown(monkeypatch):
    from types import SimpleNamespace
    from mirror import task_status
    pool=SimpleNamespace();a=SimpleNamespace(account_id='a',seat='s',binding_id='b')
    b=SimpleNamespace(account_id='a',seat='s',binding_id='other')
    monkeypatch.setattr(task_status,'LIMIT',2)
    task_status.start(pool,'one',a)
    task_status.update(pool,'one',state='checking',conversation='c')
    assert task_status.snapshot(pool,'one',a)=={'state':'checking','conversation':'c'}
    assert task_status.snapshot(pool,'one',b)=={'state':'unknown','conversation':''}
    task_status.start(pool,'two',a);task_status.start(pool,'three',a)
    assert len(pool._turn_status)==2
    assert task_status.snapshot(pool,'one',a)['state']=='unknown'
    assert task_status.snapshot(SimpleNamespace(),'three',a)['state']=='unknown'


async def test_managed_long_silence_has_transport_heartbeat_without_business_progress(monkeypatch):
    import asyncio
    from mirror import task_execution
    monkeypatch.setattr(app,'STREAM_IDLE_SECONDS',.01)
    monkeypatch.setattr(app,'STREAM_HEARTBEAT_SECONDS',.005,raising=False)
    async def source():
        yield event(message(end_turn=False,status='in_progress'))
        await asyncio.sleep(.04)
        yield event(message())+b'data: [DONE]\n\n'
    progresses=[];states=[]
    source_stream=app._send_stream(source(),lambda *a:None,200,idle_budget=lambda:.1)
    chunks=[x async for x in public_tasks.track(source_stream,kind='chat',status=200,finish=states.append,progress=progresses.append)]
    assert any(x.startswith(b':') for x in chunks)
    assert len(progresses)==2
    assert states==['completed']


async def test_current_task_status_checks_binding_and_never_reads_upstream(monkeypatch):
    import time
    from mirror import seats,tab_binding,task_status
    from tests.final_harness import setup
    from tests.conftest import ACCOUNT
    pool,client,calls,_=setup(monkeypatch,managed_sessions=True)
    key=seats.pass_key('');who=seats.Pass(ACCOUNT,'A')
    token,_=seats.issue_pass(key,ACCOUNT,'A',time.time()+300)
    headers={'cookie':seats.COOKIE+'='+token,tab_binding.HEADER:tab_binding.binding(key,who)}
    task_status.start(pool,'synthetic-task',who)
    task_status.update(pool,'synthetic-task',state='checking',conversation='conversation')
    try:
        r=await client.get('/'+tab_binding.CHECK_PATH+'?task_id=synthetic-task',headers=headers)
        assert r.status_code==200 and r.json()=={'state':'checking','conversation':'conversation'}
        r=await client.get('/'+tab_binding.CHECK_PATH+'?task_id=synthetic-task')
        assert r.status_code==401
        other,_=seats.issue_pass(key,ACCOUNT,'B',time.time()+300)
        headers={'cookie':seats.COOKIE+'='+other,tab_binding.HEADER:tab_binding.binding(key,seats.Pass(ACCOUNT,'B'))}
        r=await client.get('/'+tab_binding.CHECK_PATH+'?task_id=synthetic-task',headers=headers)
        assert r.json()=={'state':'unknown','conversation':''}
        assert calls==[]
    finally:await client.aclose();await pool.aclose()


async def test_heartbeat_reader_cancel_releases_inflight_anext(monkeypatch):
    import asyncio
    monkeypatch.setattr(app,'STREAM_HEARTBEAT_SECONDS',.001)
    closed=[]
    async def source():
        try:await asyncio.Event().wait();yield b''
        finally:closed.append(True)
    stream=app._send_stream(source(),lambda *a:None,200,idle_budget=lambda:1)
    assert (await anext(stream)).startswith(b':')
    await stream.aclose()
    assert closed==[True]


async def test_detached_close_failure_still_releases_retained_resources():
    from mirror.lifetime import Resources
    released=[];resources=Resources();resources.releases.append(lambda:released.append(True))
    release=resources.retain();await resources.close()
    class BrokenClose:
        def __aiter__(self):return self
        async def __anext__(self):raise StopAsyncIteration
        async def aclose(self):raise OSError('synthetic close failure')
    stream=public_tasks.DetachedStream(BrokenClose(),on_finished=release)
    await stream.task
    with pytest.raises(OSError,match='synthetic close'):
        async for _ in stream:pass
    assert released==[True] and not resources.active and stream.done.is_set()


async def test_task_status_leaves_receiving_even_when_source_close_fails():
    states=[]
    class BrokenClose:
        def __aiter__(self):return self
        async def __anext__(self):raise StopAsyncIteration
        async def aclose(self):raise OSError('synthetic close failure')
    with pytest.raises(OSError,match='synthetic close'):
        async for _ in public_tasks.track(BrokenClose(),kind='chat',status=200,finish=lambda _:None,on_end=states.append):
            pass
    assert states==['checking']
