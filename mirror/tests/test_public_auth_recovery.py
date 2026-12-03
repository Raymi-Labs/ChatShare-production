import time

import pytest

from mirror import seats
from tests.conftest import ACCOUNT
from tests.final_harness import setup


@pytest.mark.parametrize('path',['/auth/login','/auth/login/','/auth/logout','/auth/logout/'])
async def test_valid_public_seat_gets_local_recovery_not_official_auth(monkeypatch,path):
    pool,client,calls,_=setup(monkeypatch,managed_sessions=True,control_public='https://chatshare.tv')
    token,_=seats.issue_pass(seats.pass_key(''),ACCOUNT,'A',time.time()+300)
    try:
        r=await client.get(path+'?next=https://evil.example',headers={'cookie':seats.COOKIE+'='+token,'accept':'text/html'})
        assert r.status_code==200
        assert '返回聊天' in r.text and '重新获取授权' in r.text
        assert 'evil.example' not in r.text
        assert 'location.replace' not in r.text
        assert r.headers['cache-control']=='no-store'
        assert not calls
    finally:await client.aclose();await pool.aclose()

async def test_recovery_does_not_authorize_anonymous_or_auth_mutations(monkeypatch):
    pool,client,calls,_=setup(monkeypatch,managed_sessions=True)
    token,_=seats.issue_pass(seats.pass_key(''),ACCOUNT,'A',time.time()+300)
    try:
        r=await client.get('/auth/login');assert r.status_code==401
        r=await client.get('/auth/logout');assert r.status_code==401
        r=await client.post('/auth/login',headers={'cookie':seats.COOKIE+'='+token});assert r.status_code>=400
        r=await client.get('/api/auth/signout',headers={'cookie':seats.COOKIE+'='+token});assert r.status_code==403
        assert not calls
    finally:await client.aclose();await pool.aclose()
