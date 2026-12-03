import json

import pytest

from carpool import accounts, clock, health, slots
from tests.conftest import add_account
from tests.test_slot_worker import CONFIG, _egress, _payload, worker


@pytest.mark.parametrize('field,value', [('slot_id','vm2'),('slot_webchat','http://other'),('slot_webchat_id','remote2')])
def test_export_fenced_when_any_binding_field_changes(db, monkeypatch, field, value):
    add_account(db, credentials=False)
    at = clock.now()
    values = dict(slot_id='vm1', slot_webchat='http://vm', slot_webchat_id='remote1')
    def bind(c):
        slots.set_slot_on(c, 'acc-1', values['slot_id'], values['slot_webchat'], values['slot_webchat_id'], '', 'test', at)
    db.write_now(bind)
    job = db.write_now(lambda c: slots.claim_next_on(c, at))
    values[field] = value
    db.write_now(bind)
    egress = _egress(db)
    with pytest.raises(RuntimeError):
        worker.apply_export(db, CONFIG, job, _payload(), egress, 'UTC')
    assert db.read_now(lambda c: c.execute('SELECT count(*) FROM account_credentials').fetchone()[0]) == 0
    assert not db.write_now(lambda c: slots.finish_on(c, job['id'], False, 'late', at, worker_token=job['worker_token']))
    assert db.read_now(lambda c: accounts.get_on(c,'acc-1'))['slot_state'] == 'unverified'


def test_crashed_worker_lease_reclaimed_and_late_completion_refused(db, at):
    add_account(db)
    db.write_now(lambda c: slots.enqueue_on(c,'acc-1','export',at=at))
    first = db.write_now(lambda c: slots.claim_next_on(c,at))
    assert db.write_now(lambda c: slots.claim_next_on(c,at+1)) is None
    second = db.write_now(lambda c: slots.claim_next_on(c,at+slots.LEASE_SECONDS+1))
    assert second['id'] == first['id'] and second['attempt'] == 2
    assert first['worker_token'] != second['worker_token']
    now = at + slots.LEASE_SECONDS+2
    assert not db.write_now(lambda c: slots.finish_on(c,first['id'],True,'late',now,worker_token=first['worker_token']))
    assert db.write_now(lambda c: slots.finish_on(c,second['id'],True,'ok',now,worker_token=second['worker_token']))


@pytest.mark.parametrize('relay', ['socks5h://127.0.0.1:1080', {'vm1':'socks5h://127.0.0.1:1080'}])
def test_full_relay_configuration_loads(tmp_path,monkeypatch,relay):
    path=tmp_path/'config.json'
    path.write_text(json.dumps(dict(db='synthetic.db',relay_socks=relay,webchat={})))
    path.chmod(0o600)
    monkeypatch.setattr(worker,'CONFIG_PATH',str(path))
    assert worker.relay_for(worker.load_config(),'vm1') == 'socks5h://127.0.0.1:1080'


@pytest.mark.parametrize('status',[302,404,500,0])
def test_api_failure_never_healthy(status):
    assert health.classify(dict(page=200,api=status,signed_in=True))[0] != 'ok'


def test_probe_failure_replaces_stale_health(db,at):
    add_account(db)
    db.write_now(lambda c: c.execute("INSERT INTO account_health(account_id,state,checked_at) VALUES ('acc-1','ok',?)",(at,)))
    db.write_now(lambda c: health.record_probe_failed(c,'acc-1','timeout',at+1))
    row=db.read_now(lambda c:c.execute('SELECT * FROM account_health').fetchone())
    assert row['state']=='probe_failed' and row['checked_at']==at+1


def test_paid_migration_detects_binding_conflict_and_verifier_detects_missing_seat(tmp_path):
    from carpool.db import Db

    from carpool import migrate_v2
    from tests.test_migrate_v2 import _ent, _user, _v2
    source=tmp_path/'v2.db'
    c=_v2(source)
    _user(c,'u_1','one@example.test')
    _ent(c,'e_1','u_1')
    c.execute("INSERT INTO seats(entitlement_id,account_id,state,reason,assigned_at,released_at) VALUES ('e_1','acc-1','active','',1,0)")
    c.commit();c.close()
    found=migrate_v2.plan(source)
    target=Db(tmp_path/'target.db');target.migrate()
    from carpool import offers
    target.write_now(offers.sync_on)
    add_account(target)
    migrate_v2.apply_to(target,found,log=lambda *a:None)
    assert migrate_v2.verify_target(target,found)[1]==[]
    target.write_now(lambda c:c.execute("UPDATE seat_bindings SET seat='seat-2' WHERE entitlement_id='e_1'"))
    assert migrate_v2.verify_target(target,found)[1]
    # Repeat migration may skip only a fully identical record.
    with pytest.raises(RuntimeError): migrate_v2.apply_to(target,found,log=lambda *a:None)
    target.close()


def test_export_with_different_account_id_is_rejected(db):
    from tests.test_slot_worker import _job
    job=_job(db)
    egress=_egress(db)
    with pytest.raises(RuntimeError):worker.apply_export(db,CONFIG,job,_payload(account_id='other'),egress,'UTC')
    assert db.read_now(lambda c:c.execute('SELECT count(*) FROM account_credentials').fetchone()[0])==0
