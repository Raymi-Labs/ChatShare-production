"""PB08 upload recovery references are durable and owned, never browser proof."""
import pytest
from mirror_control import clock
from mirror_control import public_benefit as pb
from mirror_control.errors import Denied

from tests.conftest import add_account


def test_upload_recovery_requires_owned_immutable_file_set(db, at):
    with clock.frozen(at):
        add_account(db)
        from tests.seed import grant_lease
        lease = grant_lease(db,at)
        db.write_now(lambda c: pb.start_task_on(c, lease.lease_id, 'upload-task', 'upload', at))
        with pytest.raises(Denied):
            db.write_now(lambda c: pb.observe_upload_on(c, lease.lease_id, 'upload-task', ['file-owned']))
        db.write_now(lambda c: pb.claim_on(c, lease.account_id, lease.seat, 'file-owned', lease.binding_id, at))
        db.write_now(lambda c: pb.observe_upload_on(c, lease.lease_id, 'upload-task', ['file-owned']))
        db.write_now(lambda c: pb.observe_upload_on(c, lease.lease_id, 'upload-task', ['file-owned']))
        assert db.read_now(pb.pending_tasks_on)[0]['file_ids'] == ['file-owned']
        db.write_now(lambda c: pb.claim_on(c, lease.account_id, lease.seat, 'file-other', lease.binding_id, at))
        with pytest.raises(Denied):
            db.write_now(lambda c: pb.observe_upload_on(c, lease.lease_id, 'upload-task', ['file-other']))
        clock.advance(901)
        assert db.write_now(lambda c: pb.sweep_on(c, clock.now())) == 0
