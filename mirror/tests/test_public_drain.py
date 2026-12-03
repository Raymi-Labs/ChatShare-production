from types import SimpleNamespace

import pytest
from mirror.public_tasks import Draining, TaskClient
from mirror.upload_admission import start_upload


async def test_maintenance_does_not_retry_or_dispatch(monkeypatch):
    calls=[]
    class Session:
        async def __aenter__(self):return self
        async def __aexit__(self,*args):pass
        async def post(self,*args,**kwargs):
            calls.append(kwargs['json'])
            return SimpleNamespace(status_code=503,json=lambda:{'error':'deployment_draining'})
    monkeypatch.setattr('curl_cffi.requests.AsyncSession',Session)
    who=SimpleNamespace(grant_id='grant',account_id='account',seat='seat',binding_id='binding')
    client=TaskClient(SimpleNamespace(_origin='https://synthetic',_key='synthetic'))
    with pytest.raises(Draining):await start_upload(client,who,'new-upload')
    assert len(calls)==1 and calls[0]['continuation'] is False
    client.continuation=True
    with pytest.raises(Draining):await start_upload(client,who,'owned-transfer')
    assert len(calls)==2 and calls[1]['continuation'] is True
