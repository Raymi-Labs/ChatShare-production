import asyncio
from types import SimpleNamespace

import pytest
from mirror.lifetime import Resources
from mirror.public_tasks import Completion

from mirror import task_execution as execution


async def test_stalled_executor_stays_owned_until_cleanup(monkeypatch):
    now=[10.0];monkeypatch.setattr(execution.time,'monotonic',lambda:now[0])
    snapshots=[]
    class Client:
        async def __aenter__(self):return self
        async def __aexit__(self,*a):pass
        async def post(self,*a,**k):
            snapshots.append(k['json']['active']);return SimpleNamespace(status_code=200)
    monkeypatch.setattr('curl_cffi.requests.AsyncSession',Client)
    pool=SimpleNamespace(_sync=SimpleNamespace(_origin='test',_key='synthetic'))
    started=asyncio.Event();close_allowed=asyncio.Event();resources=Resources()
    async def work():
        entry=execution.register(pool,'task','chat',resources);entry.last_progress=10.0;started.set()
        try:await asyncio.Event().wait()
        finally:
            await close_allowed.wait()
            await resources.close()
    t=asyncio.create_task(work());await started.wait()
    now[0]=910
    await execution.tick(pool);await asyncio.sleep(0)
    assert snapshots[-1]==['task']
    close_allowed.set();await asyncio.gather(t,return_exceptions=True)
    await execution.tick(pool)
    assert snapshots[-1]==[]


def test_keepalive_is_not_business_progress():
    c=Completion();seen=[]
    c.feed(b': ping\n\ndata: {"type":"ping"}\n\n',progress=seen.append)
    assert seen==[]
    c.feed(b'data: {"message":{"author":{"role":"assistant"},"content":{"parts":["hello"]}}}\n\n',progress=seen.append)
    assert seen==[{'parts':['hello']}]

async def test_all_response_handles_closed_even_if_one_close_fails():
    r=Resources();closed=[]
    class Response:
        def __init__(self,n):self.n=n
        async def close(self):
            closed.append(self.n)
            if self.n==1:raise RuntimeError('close failure')
    r.responses=[Response(1),Response(2)]
    r.releases.append(lambda:closed.append('permit'))
    with pytest.raises(RuntimeError):await r.close()
    assert closed==[1,2,'permit']

def test_history_progress_ignores_other_turn_and_unstable_metadata():
    task={'conversation_id':'c','message_id':'m'}
    h={'conversation_id':'c','messages':[{'id':'other','author':{'role':'assistant'},'content':{'parts':['other']}}]}
    assert execution.history_progress(task,h)==''
    h['messages'].append({'id':'m','author':{'role':'assistant'},'content':{'parts':['one']}})
    a=execution.history_progress(task,h);h['updated_at']=123
    assert execution.history_progress(task,h)==a
    h['messages'][-1]['content']['parts']=['two']
    assert execution.history_progress(task,h)!=a

async def test_500_real_socket_cleanups_do_not_accumulate_connections():
    server_live=set()
    async def serve(reader,writer):
        server_live.add(writer)
        try:await reader.read()
        finally:
            writer.close();await writer.wait_closed();server_live.discard(writer)
    server=await asyncio.start_server(serve,'127.0.0.1',0)
    host,port=server.sockets[0].getsockname()[:2]
    try:
        for _ in range(500):
            reader,writer=await asyncio.open_connection(host,port)
            class SocketResponse:
                async def close(self):
                    writer.close();await writer.wait_closed()
            r=Resources();r.responses.append(SocketResponse());await r.close()
            await asyncio.sleep(0)
        async with asyncio.timeout(3):
            while server_live:await asyncio.sleep(.01)
        assert not server_live
    finally:
        server.close();await server.wait_closed()
        for writer in tuple(server_live):writer.close()
