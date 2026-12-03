"""Production POST resume sends SSE, not a JSON document (2026-10-20)."""
import pytest
from mirror.capabilities import Codec,response_plan
from tests.final_harness import setup,Upstream
from tests.conftest import ACCOUNT,as_seat

PATH='backend-api/f/conversation/resume'


def test_only_successful_post_resume_opts_into_sse():
    assert response_plan(PATH,'POST',200,'text/event-stream; charset=utf-8') is Codec.SSE
    for path,method,status,mime in [(PATH,'GET',200,'text/event-stream'),(PATH,'POST',403,'text/event-stream'),
        (PATH,'POST',200,'application/json'),(PATH+'/unknown','POST',200,'text/event-stream'),
        ('api/auth/session','GET',200,'text/event-stream')]:
        assert response_plan(path,method,status,mime) is Codec.JSON


async def test_resume_stream_preserves_owned_events_and_refuses_other_visitor_before_egress(monkeypatch):
    pool,client,calls,replies=setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned-conversation','A')
    payload=b'data: {"conversation_id":"owned-conversation","message":{"content":{"parts":["resumed reply"]}}}\n\ndata: [DONE]\n\n'
    replies['/'+PATH]=Upstream(payload,'text/event-stream')
    try:
        result=await client.post('/'+PATH,json={'conversation_id':'owned-conversation'},headers=as_seat('A'))
        assert result.status_code==200 and b'resumed reply' in result.content and b'[DONE]' in result.content
        assert result.headers['x-accel-buffering']=='no'
        n=len(calls)
        denied=await client.post('/'+PATH,json={'conversation_id':'owned-conversation'},headers=as_seat('B'))
        assert denied.status_code==403 and len(calls)==n
        assert pool.ledger(ACCOUNT).owns('owned-conversation','A')
        assert not pool.ledger(ACCOUNT).owns('owned-conversation','B')
    finally:await client.aclose();await pool.aclose()

async def test_resume_still_screens_credentials_and_does_not_start_new_task(monkeypatch):
    from mirror import public_tasks
    assert public_tasks.kind(PATH,'POST',b'{}') is None
    pool,client,calls,replies=setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned-conversation','A')
    replies['/'+PATH]=Upstream(b'data: {"conversation_id":"owned-conversation","accessToken":"private-resume-secret"}\n\ndata: [DONE]\n\n','text/event-stream')
    try:
        result=await client.post('/'+PATH,json={'conversation_id':'owned-conversation'},headers=as_seat('A'))
        assert b'private-resume-secret' not in result.content
        assert b'[DONE]' in result.content
    finally:await client.aclose();await pool.aclose()
