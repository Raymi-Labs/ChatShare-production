import pytest
from carpool.errors import SoldOut

from carpool import clock
from carpool import public_benefit as pb
from carpool import public_identity as identity
from tests.conftest import add_public_account as add_account


def test_new_identity_budget_persists_and_preserves_referenced_users(db,at):
    ancient=at-366*86400
    with clock.frozen(ancient):
        add_account(db)
        empty=db.write_now(lambda c:pb.create_visitor_on(c,ancient))
        owner=db.write_now(lambda c:pb.create_visitor_on(c,ancient))
        db.write_now(lambda c:pb.acquire_on(c,owner,'plus',ancient))
    for _ in range(120):db.write_now(lambda c:identity.create_on(c,'192.0.2.1','key',at))
    assert db.read_now(lambda c:pb.resolve_visitor_on(c,empty)) is None
    assert db.read_now(lambda c:pb.resolve_visitor_on(c,owner))==owner
    with pytest.raises(SoldOut):db.write_now(lambda c:identity.create_on(c,'192.0.2.1','key',at))
    from carpool.db import Db
    reopened=Db(db.path)
    try:
        with pytest.raises(SoldOut):reopened.write_now(lambda c:identity.create_on(c,'192.0.2.1','key',at))
    finally:reopened.close()
    assert db.read_now(lambda c:c.execute('SELECT count(*) FROM pb_visitors').fetchone()[0])==121
    assert db.write_now(lambda c:identity.create_on(c,'192.0.2.2','key',at))


async def test_existing_cookie_bypasses_budget_and_xff_cannot_reset_it(db,at):
    from carpool.public_web import build
    from httpx import ASGITransport, AsyncClient
    app=build(db,origin='https://test',mirror_origin='https://mirror',entry_key='key')
    with clock.frozen(at):
        token=db.write_now(lambda c:identity.create_on(c,'192.0.2.1','key',at))
        for _ in range(119):db.write_now(lambda c:identity.create_on(c,'192.0.2.1','key',at))
        async with AsyncClient(transport=ASGITransport(app=app,client=('192.0.2.1',1234)),base_url='https://test') as client:
            headers={'origin':'https://test','x-forwarded-for':'192.0.2.99'}
            assert (await client.post('/identity',headers=headers)).status_code==429
            client.cookies.set(pb.COOKIE,token)
            assert (await client.post('/identity',headers=headers)).status_code==204
            assert (await client.get('/')).status_code==200


def test_global_budget_bounds_distributed_creations_and_ipv6_rotation(db,at):
    for i in range(600):db.write_now(lambda c:identity.create_on(c,f'192.0.{i//250}.{i%250+1}','key',at))
    with pytest.raises(SoldOut):db.write_now(lambda c:identity.create_on(c,'198.51.100.1','key',at))
    assert db.read_now(lambda c:c.execute('SELECT count(*) FROM pb_visitors').fetchone()[0])==600
    for i in range(120):db.write_now(lambda c:identity.create_on(c,f'2001:db8::{i:x}','key',at+3600))
    with pytest.raises(SoldOut):db.write_now(lambda c:identity.create_on(c,'2001:db8::ffff','key',at+3600))
