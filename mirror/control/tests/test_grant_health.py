import pytest
from mirror_control import access, clock
from mirror_control.errors import Denied

from tests.conftest import add_account


def test_health_is_client_scoped_sanitized_and_fresh(db,at):
    with clock.frozen(at):
        add_account(db)
        g=db.write_now(lambda c:access.create_on(c,'business','subject','plus',at+86400,'grant-health-test',at))
        db.write_now(lambda c:c.execute("INSERT INTO account_health(account_id,state,detail,exit_ip,checked_at) VALUES ('acc-1','session_dead','PRIVATE_DETAIL','PRIVATE_IP',?)",(at,)))
        result=db.read_now(lambda c:access.health_on(c,'business',g['grant_id'],at))
        assert result['status']=='login_required' and result['checked_at']==at
        assert 'PRIVATE' not in str(result) and 'acc-1' not in str(result)
        with pytest.raises(Denied):db.read_now(lambda c:access.health_on(c,'other',g['grant_id'],at))
        stale=db.read_now(lambda c:access.health_on(c,'business',g['grant_id'],at+10801))
        assert stale['status']=='unknown'

def test_expired_grant_and_paused_account_do_not_look_healthy(db,at):
    with clock.frozen(at):
        add_account(db)
        g=db.write_now(lambda c:access.create_on(c,'business','subject','plus',at+60,'grant-health-test',at))
        assert db.read_now(lambda c:access.health_on(c,'business',g['grant_id'],at))['status']=='unknown'
        db.write_now(lambda c:c.execute("UPDATE accounts SET status='off' WHERE account_id='acc-1'"))
        assert db.read_now(lambda c:access.health_on(c,'business',g['grant_id'],at))['status']=='maintenance'
        assert db.read_now(lambda c:access.health_on(c,'business',g['grant_id'],at+61))['status']=='expired'
