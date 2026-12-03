"""Foreground authoritative history must close only its own completed work."""
from dataclasses import replace
from types import SimpleNamespace
import json
import pytest
from mirror import app, public_tasks, seats
from tests.conftest import ACCOUNT
from tests.final_harness import setup, Upstream

@pytest.mark.parametrize('case,expected', [('complete',1),('unfinished',0),('foreign_account',0),('foreign_binding',0),('foreign_turn',0)])
async def test_real_history_route_reconciles_without_another_upstream_read(monkeypatch, case, expected):
    pool, client, calls, replies=setup(monkeypatch)
    pool.template=replace(pool.template,managed_sessions=True,quota_off='all')
    events=[]
    class Sync:
        _origin='http://authority';_key='synthetic'
        async def authorize(self,who):return True
        async def hydrate(self,account):return dict(owned={},released={},bindings={'A':'b-1'},counters=[])
        async def aclose(self):pass
        def claim(self,*args):pass
        def _put(self,path,body):events.append((path,body))
    pool._sync=Sync()
    book=pool.ledger(ACCOUNT);book.bind('A','b-1');book.scoped('A','b-1').claim('conv','A')
    task=dict(kind='chat',account_id=ACCOUNT,seat='A',binding_id='b-1',conversation_id='conv',message_id='answer',lease_id='lease',task_id='task')
    if case=='foreign_account':task['account_id']='other'
    if case=='foreign_binding':task['binding_id']='other'
    if case=='foreign_turn':task['message_id']='other'
    history=dict(conversation_id='conv',messages=[dict(id='answer',author={'role':'assistant'},status='finished_successfully',end_turn=case!='unfinished')])
    class Authority:
        async def __aenter__(self):return self
        async def __aexit__(self,*args):pass
        async def get(self,*args,**kwargs):return SimpleNamespace(status_code=200,json=lambda:{'tasks':[task]})
    monkeypatch.setattr('curl_cffi.requests.AsyncSession',Authority)
    replies['/backend-api/conversation/conv']=Upstream(json.dumps(history).encode())
    import time
    token,_=seats.issue_pass(seats.pass_key(''),ACCOUNT,'A',time.time()+300,binding_id='b-1',grant_id='grant')
    try:
        result=await client.get('/backend-api/conversation/conv',headers={'cookie':seats.COOKIE+'='+token})
        assert result.status_code==200
        assert len(events)==expected
        if expected:assert events==[('tasks/finish',{'lease_id':'lease','task_id':'task','state':'completed'})]
        assert sum(isinstance(url,str) and url.endswith('/backend-api/conversation/conv') for url,_ in calls)==1
    finally:
        await client.aclose();await pool.aclose()
