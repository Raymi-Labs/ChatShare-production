import asyncio
import json

import httpx
import pytest

from mirror_control import clock, patrol_health
from tests.conftest import add_account


def proof(aid):
    return dict(account_id=aid,instance_id='mirror-fixture',page=200,api=200,signed_in=True,
                credential_version=1,identity_verified=True,identity_state='verified',
                tier_state='verified',plan_type='plus',probe_stage='plan')


@pytest.mark.asyncio
async def test_read_only_proof_is_fresh_and_scoped(db,at):
    with clock.frozen(at):
        aid = add_account(db)
        rev = db.read_now(lambda c:patrol_health.proof_on(c,aid)[0][0])
        sent = []
        def handler(request):
            sent.append(json.loads(request.content))
            return httpx.Response(200,json={**proof(aid),'unexpected':'PRIVATE_SECRET'})
        async with httpx.AsyncClient(base_url='http://mirror.test',transport=httpx.MockTransport(handler)) as client:
            result = await patrol_health.observe(db,client,'key-fixture',aid,rev,asyncio.Lock())
            assert result['state']=='ok' and result['checked_at']==at and result['stage']=='plan'
            assert 'PRIVATE_SECRET' not in repr(result)
            assert (await patrol_health.observe(db,client,'key-fixture',aid,rev+1,asyncio.Lock()))['state']=='account_changed'
        assert sent==[{'account_id':aid}]
        assert db.read_now(lambda c:c.execute('SELECT count(*) FROM account_health').fetchone()[0])==0


@pytest.mark.asyncio
async def test_probe_rejects_changed_binding_wrong_identity_and_unproven_version(db,at):
    with clock.frozen(at):
        aid = add_account(db)
        rev = db.read_now(lambda c:patrol_health.proof_on(c,aid)[0][0])
        responses = iter(({**proof(aid),'account_id':'other'}, {**proof(aid),'credential_version':None}, proof(aid)))
        async def handler(request):
            value = next(responses)
            if value['credential_version']==1 and value['account_id']==aid:
                await db.run(lambda c:c.execute('UPDATE accounts SET binding_revision=binding_revision+1 WHERE account_id=?',(aid,)))
            return httpx.Response(200,json=value)
        async with httpx.AsyncClient(base_url='http://mirror.test',transport=httpx.MockTransport(handler)) as client:
            async def check():
                return await patrol_health.observe(db,client,'key-fixture',aid,rev,asyncio.Lock())
            assert (await check())['stage']=='identity'
            assert (await check())['stage']=='credential'
            assert (await check())['state']=='account_changed'


@pytest.mark.asyncio
async def test_free_and_plan_drift_require_actual_upstream_plan_evidence(db,at):
    with clock.frozen(at):
        aid=add_account(db)
        db.write_now(lambda c:c.execute("UPDATE accounts SET tier='free' WHERE account_id=?",(aid,)))
        rev=db.read_now(lambda c:patrol_health.proof_on(c,aid)[0][0])
        values=iter((
            dict(plan_type='free',plan_status=200,tier_state='not_paid',identity_verified=False),
            dict(plan_type='free',plan_status=0,tier_state='not_paid',identity_verified=False),
            dict(plan_type='pro',plan_status=200)))
        def handler(request):
            return httpx.Response(200,json={**proof(aid),**next(values)})
        async with httpx.AsyncClient(base_url='http://mirror.test',transport=httpx.MockTransport(handler)) as client:
            async def check():
                return await patrol_health.observe(db,client,'key-fixture',aid,rev,asyncio.Lock())
            assert (await check())['state']=='ok'
            assert (await check())['state']=='api_mismatch'
            assert (await check())['state']=='tier_mismatch'
