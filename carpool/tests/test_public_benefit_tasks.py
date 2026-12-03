"""Authenticated task protocol must fence leases and account processing capacity."""
import pytest
from carpool.errors import Denied, SoldOut

from carpool import clock
from carpool import public_benefit as pb
from tests.conftest import add_public_account as add_account


def test_task_admission_is_account_wide_and_never_reopens_terminal(db, at):
    with clock.frozen(at):
        add_account(db)
        grants=[]
        for _ in range(2):
            token=db.write_now(lambda c:pb.create_visitor_on(c,at))
            lease=db.write_now(lambda c:pb.acquire_on(c,token,'plus',at))
            ticket=db.write_now(lambda c:pb.issue_on(c,token,lease.lease_id,at))
            db.write_now(lambda c:pb.consume_on(c,ticket,at))
            grants.append((ticket,lease))
        first,second=grants
        for i in range(4):
            assert db.write_now(lambda c:pb.admit_task_on(c,first[0],first[1].account_id,first[1].seat,first[1].binding_id,f'task-{i}','chat',at,account_limit=4))
        with pytest.raises(SoldOut):
            db.write_now(lambda c:pb.admit_task_on(c,second[0],second[1].account_id,second[1].seat,second[1].binding_id,'other','chat',at,account_limit=4))
        with pytest.raises(Denied):
            db.write_now(lambda c:pb.admit_task_on(c,first[0],first[1].account_id,second[1].seat,first[1].binding_id,'forged','chat',at,account_limit=4))
        assert db.write_now(lambda c:pb.finish_task_on(c,first[1].lease_id,'task-0','completed',at))
        with pytest.raises(Denied):
            db.write_now(lambda c:pb.admit_task_on(c,first[0],first[1].account_id,first[1].seat,first[1].binding_id,'task-0','chat',at,account_limit=4))
        assert db.write_now(lambda c:pb.admit_task_on(c,second[0],second[1].account_id,second[1].seat,second[1].binding_id,'other','chat',at,account_limit=4))


def test_research_reference_requires_owned_parent_and_is_immutable(db, at, monkeypatch):
    monkeypatch.setattr(clock, "now", lambda: at)
    add_account(db)
    token = db.write_now(lambda c: pb.create_visitor_on(c, at))
    lease = db.write_now(lambda c: pb.acquire_on(c, token, 'plus', at))
    db.write_now(lambda c: pb.start_task_on(c, lease.lease_id, 'job', 'chat', at))
    with pytest.raises(Denied):
        db.write_now(lambda c: pb.observe_task_on(c, lease.lease_id, 'job', 'parent', 'tool'))
    db.write_now(lambda c: pb.claim_on(c, lease.account_id, lease.seat, 'parent', lease.binding_id, at))
    db.write_now(lambda c: pb.observe_task_on(c, lease.lease_id, 'job', 'parent', 'tool'))
    db.write_now(lambda c: pb.observe_task_on(c, lease.lease_id, 'job', 'parent', 'tool'))
    pending = db.read_now(pb.pending_tasks_on)
    assert pending[0]['conversation_id'] == 'parent'
    assert pending[0]['kind'] == 'research'
    with pytest.raises(Denied):
        db.write_now(lambda c: pb.observe_task_on(c, lease.lease_id, 'job', 'parent', 'other-tool'))


def test_chat_reference_is_owned_and_does_not_downgrade_research(db, at):
    from tests.conftest import add_public_account as add_account
    with clock.frozen(at):
        add_account(db, 'chat-account')
        token = db.write_now(lambda c: pb.create_visitor_on(c, at))
        lease = db.write_now(lambda c: pb.acquire_on(c, token, 'plus', at))
        db.write_now(lambda c: pb.start_task_on(c, lease.lease_id, 'job', 'chat', at))
        with pytest.raises(Denied):
            db.write_now(lambda c: pb.observe_chat_on(c, lease.lease_id, 'job', 'parent', 'reply'))
        db.write_now(lambda c: pb.claim_on(c, lease.account_id, lease.seat, 'parent', lease.binding_id, at))
        db.write_now(lambda c: pb.observe_chat_on(c, lease.lease_id, 'job', 'parent', 'reply'))
        task = db.read_now(pb.pending_tasks_on)[0]
        assert task['kind'] == 'chat' and task['message_id'] == 'reply'
        with pytest.raises(Denied):
            db.write_now(lambda c: pb.observe_chat_on(c, lease.lease_id, 'job', 'foreign', 'reply'))
        db.write_now(lambda c: pb.observe_task_on(c, lease.lease_id, 'job', 'parent', 'tool'))
        db.write_now(lambda c: pb.observe_chat_on(c, lease.lease_id, 'job', 'parent', 'final'))
        assert db.read_now(pb.pending_tasks_on)[0]['kind'] == 'research'
