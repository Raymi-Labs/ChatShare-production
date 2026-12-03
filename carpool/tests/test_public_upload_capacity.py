"""File I/O and model generations must not consume each other's permits."""
import pytest
from carpool.errors import SoldOut

from carpool import clock
from carpool import public_benefit as pb
from tests.conftest import add_public_account as add_account


@pytest.mark.parametrize('limit',[4, pb.DEFAULT_ACCOUNT_LIMIT])
@pytest.mark.parametrize('first,second',[('chat','upload'),('upload','chat'),('research','upload')])
def test_busy_generation_and_upload_have_independent_bounded_admission(db,at,first,second,monkeypatch,limit):
    monkeypatch.setattr(clock,"now",lambda:at)
    add_account(db)
    visitor=db.write_now(lambda c:pb.create_visitor_on(c,at))
    lease=db.write_now(lambda c:pb.acquire_on(c,visitor,'plus',at))
    ticket=db.write_now(lambda c:pb.issue_on(c,visitor,lease.lease_id,at))
    db.write_now(lambda c:pb.consume_on(c,ticket,at))
    def admit(name,kind):
        return db.write_now(lambda c:pb.admit_task_on(c,ticket,lease.account_id,lease.seat,lease.binding_id,name,kind,at,account_limit=limit))
    for i in range(limit):admit(f'first-{i}',first)
    with pytest.raises(SoldOut):admit('extra-first',first)
    for i in range(limit):admit(f'second-{i}',second)
    with pytest.raises(SoldOut):admit('extra-second',second)
    # All real work still prevents idle expiry, regardless of admission class.
    assert db.write_now(lambda c:pb.sweep_on(c,at+901))==0
    db.write_now(lambda c:pb.finish_task_on(c,lease.lease_id,'second-0','completed',at))
    admit('replacement-second',second)
    with pytest.raises(SoldOut):admit('still-full-first',first)
