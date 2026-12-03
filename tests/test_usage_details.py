"""Producer identity, durable terminal outcomes and literal export safety."""
import pytest
from utils import store, entitlement_store, usage_details as details


@pytest.fixture
def owner(db):
    email = 'usage-unit@example.test'
    store.create_user_with_trial(email, password_hash='synthetic', seed='usage-unit-seed',
                                 status='active', trial_tier='plus', trial_total=3)
    store.create_order('usage-unit-order', email, 'plus-shared-1m', '39')
    store.activate_order('usage-unit-order', 2_000_000_000)
    eid = entitlement_store.sync_user_entitlements(email)['entitlements'][0]['entitlement_id']
    return email, store.get_user_auth(email)['user_id'], eid


def test_paid_producer_survives_reopen_and_never_rewrites_terminal_result(owner):
    email, uid, eid = owner
    request_id = details.start(user_id=uid, entitlement_id=eid, generation_kind='chat', now=100)
    assert details.query(email=email)['records'][0]['outcome'] == 'processing'
    assert details.start(user_id=uid, entitlement_id=eid, generation_kind='chat', request_id=request_id, now=101) == request_id
    assert not details.finish(request_id, outcome='success', now=99)
    assert details.finish(request_id, outcome='success', now=102)
    assert not details.finish(request_id, outcome='failed', now=103)
    store.init_db()
    result = details.query(email=email)
    assert result['summary']['total'] == result['summary']['success'] == 1
    assert result['records'][0] == dict(request_id=request_id, generation_kind='chat', outcome='success',
                                      trial_charge=0, occurred_at=100)
    assert details.query(email='someone-else@example.test')['records'] == []


def test_producer_rejects_owner_and_request_identity_conflict(owner):
    _, uid, eid = owner
    with pytest.raises(ValueError):
        details.start(user_id='foreign', entitlement_id=eid)
    rid = details.start(user_id=uid, entitlement_id=eid, generation_kind='chat')
    with pytest.raises(ValueError):
        details.start(user_id=uid, entitlement_id=eid, generation_kind='research', request_id=rid)
    with pytest.raises(ValueError):
        details.finish(rid, outcome='invented')
    with pytest.raises(ValueError):
        details.query(email='')


def test_filter_limit_does_not_truncate_summary(owner):
    email, uid, eid = owner
    for index in range(3):
        details.start(user_id=uid, entitlement_id=eid, generation_kind='research', now=100 + index)
    result = details.query(email=email, filters=details.Filters(limit=1, generation_kind='research'))
    assert len(result['records']) == 1 and result['summary']['total'] == 3
    assert details.query(email=email, filters=details.Filters(since=101, until=102))['summary']['total'] == 1


@pytest.mark.parametrize('value', ['=SUM(1,2)', '\t@SUM(1)', ' +2', '\n-1'])
def test_csv_escapes_leading_whitespace_and_formula_markers(value):
    result = details.csv_text([dict(request_id=value, generation_kind='unknown', outcome='failed', trial_charge=0, occurred_at=0)])
    assert "'" + value in result
