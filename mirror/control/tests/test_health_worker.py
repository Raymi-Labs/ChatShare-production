import httpx
import pytest
from mirror_control import clock
from tests.conftest import add_account


@pytest.mark.asyncio
async def test_cycle_records_real_result_once_and_preserves_credentials(db, at):
    from mirror_control.health_worker import cycle
    with clock.frozen(at):
        add_account(db)
        before=db.read_now(lambda c:list(c.execute('SELECT * FROM account_credentials')))
        calls=[]
        def handler(request):
            calls.append(request)
            assert request.headers['x-mirror-internal-key']=='synthetic'
            return httpx.Response(200,json={'page':200,'api':200,'signed_in':True,'identity_verified':True})
        async with httpx.AsyncClient(base_url='http://mirror.test',transport=httpx.MockTransport(handler)) as client:
            assert await cycle(db,client,'synthetic')==1
            assert await cycle(db,client,'synthetic')==0
        assert len(calls)==1
        assert db.read_now(lambda c:c.execute('SELECT state FROM account_health').fetchone()[0])=='ok'
        assert [tuple(r) for r in before]==db.read_now(lambda c:[tuple(r) for r in c.execute('SELECT * FROM account_credentials')])


@pytest.mark.asyncio
async def test_failed_probe_does_not_retry_immediately_or_store_raw_response(db,at):
    from mirror_control.health_worker import cycle
    with clock.frozen(at):
        add_account(db)
        calls=[]
        def handler(request):
            calls.append(1)
            return httpx.Response(503,text='PRIVATE_SECRET')
        async with httpx.AsyncClient(base_url='http://mirror.test',transport=httpx.MockTransport(handler)) as client:
            await cycle(db,client,'synthetic')
            await cycle(db,client,'synthetic')
        row=db.read_now(lambda c:dict(c.execute('SELECT * FROM account_health').fetchone()))
        assert calls==[1] and row['state']=='probe_failed'
        assert 'PRIVATE' not in str(row)


@pytest.mark.asyncio
async def test_cycle_limits_batch_and_does_not_probe_paused_accounts(db,at):
    from mirror_control.health_worker import cycle
    with clock.frozen(at):
        for i in range(7):add_account(db,account_id=f'acc-{i}',status='off' if i==0 else 'active')
        calls=[]
        def handler(request):
            import json
            calls.append(json.loads(request.content)['account_id'])
            return httpx.Response(200,json={'page':429,'api':429})
        async with httpx.AsyncClient(base_url='http://mirror.test',transport=httpx.MockTransport(handler)) as client:
            assert await cycle(db,client,'synthetic')==4
        assert len(calls)==4 and 'acc-0' not in calls
