import asyncio

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from mirror_control import clock, commerce, management, public_pool_policy
from mirror_control.web import build

from tests.conftest import add_account


@pytest.mark.anyio
async def test_single_plus_account_admits_six_public_users(db):
    with clock.frozen(1767225600):
        for aid in ('public-plus', 'paid-plus'):
            add_account(db, aid)
            db.write_now(lambda c: commerce.enroll_on(c, aid, clock.now()))
        add_account(db, 'unlabeled-plus')
        db.write_now(lambda c: commerce.enroll_on(c, 'unlabeled-plus', clock.now()))
        db.write_now(lambda c: public_pool_policy.set_site_on(c, 'public-plus', 'public', clock.now()))
        db.write_now(lambda c: public_pool_policy.set_site_on(c, 'paid-plus', 'commercial', clock.now()))
        assert not db.read_now(public_pool_policy.active_on)
        db.write_now(lambda c: public_pool_policy.activate_on(c, clock.now()))
        paid = db.read_now(lambda c: commerce._candidates(c, 'plus', 'shared_5', clock.now()))
        assert [row['account_id'] for row in paid] == ['paid-plus']
        app = build(db, origin='https://control.test', mirror_origin='https://mirror.test',
                    entry_key='synthetic')
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url='https://control.test',
                               headers={'x-mirror-internal-key': 'synthetic'}) as client:
            async def reserve(i, preferred='public-plus'):
                return await client.post('/internal/alloc/reserve', json={
                    'site': 'public', 'request_id': f'public-request-{i}',
                    'qualified': True, 'preferred': preferred})

            assert (await reserve(0, 'paid-plus')).status_code == 409
            attempts = await asyncio.gather(*(reserve(i) for i in range(1, 8)))
            grants = [r for r in attempts if r.status_code == 200]
            assert len(grants) == 6
            assert all(r.json()['account_id'] == 'public-plus' for r in grants)
            assert sorted(r.status_code for r in attempts) == [200] * 6 + [409]
            assert (await reserve(9)).status_code == 409
            directory = (await client.get('/internal/alloc/directory')).json()
            assert len(directory['accounts']) == 1
            assert directory['accounts'][0]['public_occupied'] == 6
            assert not directory['accounts'][0]['can_enter']
            assert directory['categories'][0]['quota'] == 6
            winner = next(i for i,r in enumerate(attempts,1) if r.status_code == 200)
            assert grants[0].json()['expires_at'] == clock.now()+1800
            assert (await reserve(winner)).json() == grants[0].json()
            params = {'lease_id': grants[0].json()['lease_id'], 'account_id':'public-plus'}
            assert (await client.get('/internal/alloc/public-deadline',params=params)).json() == {
                'expires_at':clock.now()+1800}
            assert (await client.get('/internal/alloc/public-deadline',
                                     params={**params,'account_id':'paid-plus'})).json() == {'expires_at':None}
            release = await client.post('/internal/alloc/release', json={
                'site': 'public', 'lease_id': grants[0].json()['lease_id']})
            assert release.json() == {'released': True}
            repeat = await client.post('/internal/alloc/release', json={
                'site': 'public', 'lease_id': grants[0].json()['lease_id']})
            assert repeat.json() == release.json()
            assert (await client.get('/internal/alloc/public-deadline',params=params)).json() == {
                'expires_at':clock.now()}
            assert (await reserve(winner)).status_code == 409
            assert (await client.post('/internal/alloc/reserve',json={'site':'public',
                'request_id':'late','preferred':'public-plus','reserve_before':clock.now()})).status_code == 409
            assert (await reserve(8)).status_code == 200


def test_activation_does_not_cut_off_unlabeled_commercial_grant(db):
    from mirror_control import access
    with clock.frozen(1767225600):
        for aid in ('public-plus', 'paid-pro', 'not-yet-labeled'):
            add_account(db, aid, tier='pro' if aid == 'paid-pro' else 'plus')
        db.write_now(lambda c: public_pool_policy.set_site_on(c, 'public-plus', 'public', clock.now()))
        db.write_now(lambda c: public_pool_policy.set_site_on(c, 'paid-pro', 'commercial', clock.now()))
        db.write_now(lambda c: commerce.enroll_on(c, 'public-plus', clock.now()))
        db.write_now(lambda c: access.create_on(c, 'client', 'subject', 'plus',
                                               clock.now()+3600, 'key', clock.now()))
        with pytest.raises(ValueError, match='unassigned_commercial_account_in_use'):
            db.write_now(lambda c: public_pool_policy.activate_on(c, clock.now()))
        assert not db.read_now(public_pool_policy.active_on)
        with pytest.raises(ValueError, match='public_account_has_commercial_history'):
            db.write_now(lambda c: public_pool_policy.set_site_on(
                c, 'not-yet-labeled', 'public', clock.now()))
        db.write_now(lambda c: public_pool_policy.set_site_on(
            c, 'not-yet-labeled', 'commercial', clock.now()))
        db.write_now(lambda c: public_pool_policy.activate_on(c, clock.now()))
        assert db.read_now(public_pool_policy.active_on)


def test_archive_hides_unused_account_and_leaves_a_record(db):
    aid = add_account(db)
    before = db.read_now(lambda c: management.list_on(c, 'live-pool', '', 1))
    assert before['total'] == 1 and before['rows'][0]['account_id'] == aid
    assert 'proxy_url' not in before['rows'][0]
    def archive(c):
        info = management.row_on(c, 'accounts', aid)
        return management.mutate_on(c, 'operator', {
            'operation_id': 'public-pool-archive-01', 'resource': 'accounts',
            'target': aid, 'action': 'archive', 'reason': 'unused account',
            'version': management.digest(info), 'values': {},
        }, clock.now())
    assert db.write_now(archive)['state'] == 'applied'
    assert db.read_now(lambda c: management.list_on(c, 'accounts', '', 1))['total'] == 0
    assert db.read_now(lambda c: management.list_on(c, 'inventory', '', 1))['total'] == 0
    assert db.read_now(lambda c: management.list_on(c, 'live-pool', '', 1))['total'] == 0
    assert db.read_now(lambda c: management.row_on(c, 'archived-accounts', aid))['status'] == 'off'


def test_archive_leaves_referenced_proxy_unchanged(db):
    add_account(db)
    def archive(c):
        proxy = 'g-fixture-slot'
        info = management.row_on(c, 'proxies', proxy)
        return management.mutate_on(c, 'operator', {
            'operation_id': 'public-pool-archive-02', 'resource': 'proxies',
            'target': proxy, 'action': 'archive', 'reason': 'proxy still referenced',
            'version': management.digest(info), 'values': {},
        }, clock.now())
    with pytest.raises(HTTPException) as error:
        db.write_now(archive)
    assert error.value.status_code == 409
    assert db.read_now(lambda c: management.row_on(c, 'proxies', 'g-fixture-slot'))['state'] == 'active'
