import asyncio
import json
from types import SimpleNamespace

import pytest
from mirror.accounts import Account, AccountSourceUnavailable, StaticAccounts
from mirror.config import Settings
from mirror.cookies import Jar
from mirror.pool import Pool
from mirror.upstream import Gate

from mirror import app

SESSION='__Secure-next-auth.session-token'

def test_cookie_session_family_and_expiry_are_atomic():
    jar=Jar({SESSION+'.0':'old0',SESSION+'.1':'old1','theme':'dark'})
    jar.learn([SESSION+'=new; Path=/; Domain=.chatgpt.com'])
    assert jar.snapshot()=={SESSION:'new','theme':'dark'}
    jar.learn([SESSION+'.0=a; Path=/',SESSION+'.1=b; Path=/'])
    assert SESSION not in jar.snapshot()
    jar.learn([SESSION+'.0=c; Path=/'])
    assert jar.snapshot()=={SESSION+'.0':'c','theme':'dark'}
    jar.learn([SESSION+'.0=x; Max-Age=0; Path=/'])
    assert jar.snapshot()=={'theme':'dark'}
    jar.learn(['theme=x; Expires=Wed, 01 Jan 2020 00:00:00 GMT; Path=/'])
    assert jar.snapshot()=={}
    jar.learn(['foreign=x; Domain=evil.test; Path=/','narrow=x; Path=/private'])
    assert jar.header()==''


async def test_cancelled_prime_waiter_does_not_poison_shared_task():
    proceed=asyncio.Event()
    task=asyncio.create_task(proceed.wait())
    worker=SimpleNamespace(prime=task)
    waiter=asyncio.create_task(Pool._primed(worker))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError): await waiter
    assert not task.cancelled()
    proceed.set()
    await Pool._primed(worker)


async def test_gate_rotation_waits_for_inflight_lease():
    gate=Gate(Settings(upstream_origin="https://chatgpt.com",proxy=None,cookies={},user_agent="T",originator="chatgpt.com"))
    gate._hold()
    gate.retire()
    await asyncio.sleep(0)
    assert not gate._closed
    gate._release()
    await gate._retirement
    assert gate._closed
    await gate.aclose()


async def test_unprofiled_real_account_refused_before_prime(monkeypatch):
    pool=Pool(Settings(upstream_origin="https://chatgpt.com",proxy=None,cookies={},user_agent="T",originator="chatgpt.com"),StaticAccounts([Account('a',access_token='synthetic')]))
    async def forbidden(*a,**k): pytest.fail('unprofiled account went upstream')
    monkeypatch.setattr(Gate,'prime',forbidden)
    with pytest.raises(AccountSourceUnavailable): await pool.worker('a')
    await pool.aclose()


@pytest.mark.parametrize('raw,expected',[
    (b'data: [DONE]\n\n',True),
    (b'data: {"type":"message_stream_complete"}\n\n',True),
    (b'data: {"text":"[DONE] message_stream_complete"}\n\n',False),
    (b'data: [DONE]\n\ndata: {"error":"failed"}\n\n',False),
    (b'data: [DONE]',False),
])
async def test_sse_completion_is_semantic_and_independent_of_chunking(raw,expected):
    for cut in range(1,len(raw)):
        async def source():
            yield raw[:cut]
            yield raw[cut:]
        outcomes=[]
        received=[]
        async def consume():
            async for part in app._send_stream(source(),lambda ok,detail:outcomes.append(ok),200):
                received.append(part)
        if not expected and b'"error"' not in raw:
            with pytest.raises(app.IncompleteStream):
                await consume()
        else:
            await consume()
        assert b''.join(received)==raw
        assert outcomes==[expected]


def test_body_worker_count_is_bounded(monkeypatch):
    """The body executor must not size itself from the host's CPU count.

    Inside a two-CPU container `os.cpu_count()` still reports the host's cores;
    an unbounded default executor multiplied the retained malloc arenas. The
    default is four and the operator can only narrow it.
    """
    monkeypatch.delenv('MIRROR_BODY_WORKERS', raising=False)
    assert app.body_workers() == 4
    monkeypatch.setenv('MIRROR_BODY_WORKERS', '2')
    assert app.body_workers() == 2
    monkeypatch.setenv('MIRROR_BODY_WORKERS', '0')
    assert app.body_workers() == 1
    monkeypatch.setenv('MIRROR_BODY_WORKERS', '99')
    assert app.body_workers() == 16
    monkeypatch.setenv('MIRROR_BODY_WORKERS', 'many')
    assert app.body_workers() == 4


def test_history_follows_selected_branch_and_rejects_cycles():
    from mirror import reader
    def node(parent,text):return {'parent':parent,'message':{'author':{'role':'assistant'},'content':{'parts':[text]}}}
    doc={'current_node':'new','mapping':{'root':node(None,'question'),'old':node('root','discarded'),'new':node('root','chosen')}}
    assert [m['text'] for m in reader.extract(json.dumps(doc).encode())['messages']]==['question','chosen']
    doc['mapping']['root']['parent']='new'
    with pytest.raises(reader.Unreadable):reader.extract(json.dumps(doc).encode())
    doc['current_node']='missing'
    with pytest.raises(reader.Unreadable):reader.extract(json.dumps(doc).encode())


async def test_delayed_old_snapshot_cannot_replace_new_gate(monkeypatch):
    from dataclasses import replace
    account=Account('a',version=2,binding_version=3,access_token='synthetic')
    registry=StaticAccounts([account])
    settings=Settings(upstream_origin='http://127.0.0.1:1',proxy=None,cookies={},user_agent='T',originator='')
    pool=Pool(settings,registry)
    async def prime(self):pass
    monkeypatch.setattr(Gate,'prime',prime)
    first=await pool.worker('a')
    async def old(_):return replace(account,version=1,binding_version=2)
    monkeypatch.setattr(registry,'get',old)
    assert await pool.worker('a') is first
    assert not first.gate._closed
    await pool.aclose()


async def test_authority_500_retains_bounded_copy_but_403_revokes(monkeypatch):
    import time

    from mirror.accounts import AccountSourceUnauthorized, CarpoolAccounts
    registry=CarpoolAccounts('http://unused','key')
    account=Account('a')
    registry._cache['a']=(account,time.monotonic()-301)
    async def temporary(_):raise AccountSourceUnavailable('500')
    monkeypatch.setattr(registry,'_ask',temporary)
    assert await registry.get('a') is account
    registry._cache['a']=(account,time.monotonic()-601)
    with pytest.raises(AccountSourceUnavailable):await registry.get('a')
    registry._cache['a']=(account,time.monotonic()-301)
    async def forbidden(_):raise AccountSourceUnauthorized('403')
    monkeypatch.setattr(registry,'_ask',forbidden)
    with pytest.raises(AccountSourceUnauthorized):await registry.get('a')
    assert 'a' not in registry._cache
