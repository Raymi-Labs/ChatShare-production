import time
from mirror import seats


def test_release_reuse_restart_hydrate_keeps_binding_boundary(tmp_path):
    path = str(tmp_path / 'ledger.json')
    book = seats.SeatBook(path)
    book.bind('seat-1', 'b-1')
    old = book.scoped('seat-1', 'b-1')
    old.claim('old-conversation', 'seat-1')
    key = seats.pass_key('synthetic-key')
    token, _ = seats.issue_pass(key, 'account', 'seat-1', time.time()+100, binding_id='b-1')
    book.evict('seat-1', 'b-1')
    book.bind('seat-1', 'b-2')
    assert not old.claim('late-file', 'seat-1')
    book = seats.SeatBook(path)
    book.merge({'old-conversation': 'seat-1@b-1'}, bindings={'seat-1': 'b-2'})
    assert seats.read_pass(key, token, lambda _: book) is None
    assert not book.scoped('seat-1', 'b-2').owns('old-conversation', 'seat-1')
    assert not book.scoped('seat-1', 'b-2').owns('late-file', 'seat-1')
    book.evict('seat-1', 'b-1')  # Delayed duplicate release must not evict B.
    assert book.current('seat-1', 'b-2')

from tests.test_multi import two, KEY, LIST
from tests.conftest import ACCOUNT
from mirror import app, entry
from curl_cffi.requests import AsyncSession
import pytest


def bound_header(binding):
    value,_=seats.issue_pass(seats.pass_key(KEY),ACCOUNT,'seat-1',time.time()+3600,
                             binding_id=binding,grant_id='synthetic-grant')
    return {'Cookie':seats.COOKIE+'='+value}


async def test_socket_release_reuse_restart_cache_and_every_resource(two,monkeypatch):
    base,pool,upstream=two
    book=pool.ledger(ACCOUNT)
    book.bind('seat-1','b-1')
    book.scoped('seat-1','b-1').claim('c-new','seat-1')
    book.scoped('seat-1','b-1').claim('old-file','seat-1')
    async with AsyncSession() as client:
        old=await client.get(base+LIST,headers=bound_header('b-1'))
        assert 'c-new' in old.text
        assert app._cache
        r=await client.post(base+'/'+entry.RELEASE_PATH,headers={'x-mirror-internal-key':KEY},
                           json={'account_id':ACCOUNT,'seat':'seat-1','binding_id':'b-1'})
        assert r.status_code==200
        assert not any(k[0]=='list' for k in app._cache)
        book.bind('seat-1','b-2')
        # Close all connections and workers before re-opening persistent state.
        await pool.aclose()
        pool._ledgers.clear();pool._hydrated.clear();pool._usages.clear()
        class Sync:
            async def hydrate(self,account):
                return dict(owned={'c-new':'seat-1@b-1'},released={},bindings={'seat-1':'b-2'},counters=[])
            async def authorize(self,who):return who.binding_id=='b-2'
            async def aclose(self):pass
            def titles(self,*args):pass
        pool._sync=Sync()
        fresh=await client.get(base+LIST,headers=bound_header('b-2'))
        assert fresh.status_code==200 and fresh.json()['items']==[]
        async def forbidden(*args,**kwargs):pytest.fail('revoked/foreign resource reached Gate')
        for name in ['open','prime','access_token']:
            monkeypatch.setattr(app.Gate,name,forbidden)
        requests=[('GET','backend-api/conversation/c-new',None),
                  ('GET','backend-api/files/download/old-file',None),
                  ('POST','backend-api/files/upload_reservations/old-file/complete',{}),
                  ('POST','backend-api/f/conversation/prepare',{'conversation_id':'c-new'}),
                  ('POST',app.SEND_PATH,{'conversation_id':'c-new'}),
                  ('POST',app.SEND_PATH,{'messages':[{'metadata':{'attachments':[{'id':'old-file'}]}}]})]
        for method,path,body in requests:
            r=await client.request(method,base+'/'+path,json=body,headers=bound_header('b-2'))
            assert r.status_code==403
        # Old pass is denied even when it is the first request after restart.
        pool._hydrated.clear();pool._ledgers.clear()
        r=await client.get(base+LIST,headers=bound_header('b-1'))
        assert r.status_code==401


async def test_failed_hydrate_never_becomes_authorization(two,monkeypatch):
    base,pool,_=two
    class Broken:
        async def hydrate(self,account): raise RuntimeError('unavailable')
        async def aclose(self):pass
    pool._sync=Broken()
    async def forbidden(*args,**kwargs):pytest.fail('failed hydrate reached Gate')
    monkeypatch.setattr(app.Gate,'prime',forbidden)
    async with AsyncSession() as client:
        for _ in range(2):
            r=await client.get(base+LIST,headers=bound_header('b-1'))
            assert r.status_code==503
    assert ACCOUNT not in pool._hydrated


async def test_release_stops_inflight_stream_and_closes_source(tmp_path):
    from types import SimpleNamespace
    book = seats.SeatBook(str(tmp_path / 'ledger.json'))
    book.bind('seat-1', 'b-1')
    closed = []
    async def source():
        try:
            yield b'first'
            book.evict('seat-1', 'b-1')
            book.bind('seat-1', 'b-2')
            yield b'old-private-tail'
        finally:
            closed.append(True)
    who = SimpleNamespace(seat='seat-1', binding_id='b-1')
    assert b''.join([chunk async for chunk in app._bound_stream(source(), book, who)]) == b'first'
    assert closed == [True]
