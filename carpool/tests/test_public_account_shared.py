"""Account-sharing does not transfer creator attribution or task identity."""
import pytest
from carpool.errors import Denied
from carpool.public_history import reference_on, titles_on

from carpool import clock
from carpool import public_benefit as pb
from tests.conftest import add_public_account as add_account


def test_shared_history_requires_current_account_and_recovers_exact_account(db, at):
    with clock.frozen(at):
        for aid in ('a','b'):
            add_account(db,aid,at=at)
        people=[db.write_now(lambda c:pb.create_visitor_on(c,at)) for _ in range(3)]
        def acquire(who,aid):
            return db.write_now(lambda c:pb.acquire_on(c,who,'plus',at,account_id=aid,queue_enabled=False))
        original=acquire(people[0],'a')
        db.write_now(lambda c:pb.claim_on(c,'a',original.seat,'chat-a',original.binding_id,at))
        db.write_now(lambda c:reference_on(c,'a','chat-a',at))
        shared=acquire(people[1],'a')
        acquire(people[2],'b')
        assert [x['content_id'] for x in db.read_now(lambda c:pb.history_on(c,people[1]))['items']]==['chat-a']
        assert not db.read_now(lambda c:pb.history_on(c,people[2]))['items']
        assert db.write_now(lambda c:titles_on(c,'a',shared.seat,shared.binding_id,{'chat-a':'shared title'},at))==1
        assert db.read_now(lambda c:pb.resume_target_on(c,people[1],'chat-a'))['account_id']=='a'
        assert db.read_now(lambda c:pb.resume_target_on(c,people[2],'chat-a')) is None
        db.write_now(lambda c:pb.release_on(c,people[1],shared.lease_id,at))
        assert db.read_now(lambda c:pb.resume_target_on(c,people[1],'chat-a')) is None
        assert db.read_now(lambda c:c.execute('select owner_id from pb_content where content_id=?',('chat-a',)).fetchone()[0])==original.owner_id


def test_shared_continuation_has_own_task_and_cannot_cross_accounts(db, at):
    with clock.frozen(at):
        for aid in ('a','b'):
            add_account(db,aid,at=at)
        who=[db.write_now(lambda c:pb.create_visitor_on(c,at)) for _ in range(3)]
        leases=[db.write_now(lambda c,w=w,a=a:pb.acquire_on(c,w,'plus',at,account_id=a,queue_enabled=False))
                for w,a in zip(who,('a','a','b'), strict=False)]
        db.write_now(lambda c:pb.claim_on(c,'a',leases[0].seat,'chat-a',leases[0].binding_id,at))
        for i in (1,2):
            db.write_now(lambda c,i=i:pb.start_task_on(c,leases[i].lease_id,'task-'+str(i),'chat',at))
        db.write_now(lambda c:pb.observe_chat_on(c,leases[1].lease_id,'task-1','chat-a','message'))
        with pytest.raises(Denied):
            db.write_now(lambda c:pb.observe_chat_on(c,leases[2].lease_id,'task-2','chat-a','message'))
        with pytest.raises(Denied):
            db.write_now(lambda c:pb.observe_chat_on(c,leases[0].lease_id,'task-1','chat-a','message'))
