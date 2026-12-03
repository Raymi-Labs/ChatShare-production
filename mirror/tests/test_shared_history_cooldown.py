import time
from types import SimpleNamespace

import pytest

from mirror import public_tasks, seats
from tests.conftest import ACCOUNT
from tests.final_harness import Upstream, setup


@pytest.mark.parametrize('first,second',[
    ('/backend-api/conversations','/backend-api/conversation/owned'),
    ('/backend-api/conversation/owned','/backend-api/conversations'),
])
async def test_account_history_routes_share_429(monkeypatch,first,second):
    pool,client,calls,replies=setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned','A')
    token,_=seats.issue_pass(seats.pass_key(''),ACCOUNT,'A',time.time()+300)
    headers={'cookie':seats.COOKIE+'='+token}
    replies[first]=lambda:Upstream(b'{}',status=429,headers=[('retry-after','35')])
    try:
        assert (await client.get(first,headers=headers)).status_code==429
        before=len(calls)
        answer=await client.get(second,headers=headers)
        assert answer.status_code==429
        assert len(calls)==before
        worker=await pool.worker(ACCOUNT)
        with pytest.raises(public_tasks.RecoveryUnavailable):
            await public_tasks._read_recovery(worker,'conversation/owned')
        assert len(calls)==before
    finally:await client.aclose();await pool.aclose()

async def test_recovery_429_blocks_frontend_but_not_file_recovery(monkeypatch):
    pool,client,calls,replies=setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned','A')
    replies['/backend-api/conversation/owned']=lambda:Upstream(b'{}',status=429,headers=[('retry-after','35')])
    token,_=seats.issue_pass(seats.pass_key(''),ACCOUNT,'A',time.time()+300)
    try:
        worker=await pool.worker(ACCOUNT)
        with pytest.raises(public_tasks.RecoveryUnavailable):
            await public_tasks._read_recovery(worker,'conversation/owned')
        before=len(calls)
        answer=await client.get('/backend-api/conversations',headers={'cookie':seats.COOKIE+'='+token})
        assert answer.status_code==429 and len(calls)==before
        assert await public_tasks._read_recovery(worker,'files/file-test')=={}
        assert len(calls)>before
    finally:await client.aclose();await pool.aclose()

def test_cooldown_deadline_is_shared_bounded_by_time_not_extended_by_reads(monkeypatch):
    from mirror import history_cooldown
    now=[100.0]
    monkeypatch.setattr(history_cooldown.time,'monotonic',lambda:now[0])
    gate=SimpleNamespace();other=SimpleNamespace()
    history_cooldown.observe(gate,'35')
    now[0]=110
    assert history_cooldown.remaining(gate)==25
    history_cooldown.observe(gate,'2')
    assert history_cooldown.remaining(gate)==25
    assert history_cooldown.remaining(other)==0
    now[0]=135
    assert history_cooldown.remaining(gate)==0
