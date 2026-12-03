"""Production preparation must be repeatable and strictly test-user scoped."""
import importlib.util
from pathlib import Path
import pytest
from utils import store

spec=importlib.util.spec_from_file_location('acceptance_resources',Path(__file__).resolve().parents[1]/'scripts/e2e/release/resources_remote.py')
resources=importlib.util.module_from_spec(spec);spec.loader.exec_module(resources)

def test_real_user_mutation_refused_before_database_access():
    with pytest.raises(ValueError,match='reserved acceptance'):
        resources.main({'action':'cleanup','run':'sample','actors':[{'label':'X','email':'customer@example.com'}]})

def test_unknown_action_is_rejected():
    with pytest.raises(ValueError,match='Unknown resource'):
        resources.main({'action':'drop','actors':[]})

def test_create_is_idempotent_and_does_not_start_trial(db):
    from utils import chat_sessions
    with store._connect() as conn: chat_sessions.migrate(conn)
    actor={'label':'T','email':'qa-t-test@acceptance.chatshare.test','password':'test-not-a-real-password'}
    request={'action':'create','run':'sample','actors':[actor]}
    first=resources.main(request)
    second=resources.main(request)
    assert first['actors'][0]['user_id']==second['actors'][0]['user_id']
    assert first['actors'][0]['trial']=={'started_at':None,'expires_at':None}
    assert store.get_trial_grant(actor['email'])['total'] > 0
    assert second['actors'][0]['seats']==[]
    assert second['actors'][0]['entitlements']==[]

def test_cleanup_refuses_non_award_even_in_reserved_namespace(db):
    import hashlib
    from utils import chat_sessions
    with store._connect() as conn:chat_sessions.migrate(conn)
    actor={'label':'C','email':'qa-c-safe@acceptance.chatshare.test','password':'testing-not-real-password'}
    resources.main({'action':'create','actors':[actor]})
    oid='qa-'+hashlib.sha256(('sample'+actor['email']+'plusshared').encode()).hexdigest()[:32]
    store.create_order(oid,actor['email'],'plus-shared-1m','1.00',payment_method='real-payment')
    with pytest.raises(ValueError,match='non-test order'):
        resources.main({'action':'cleanup','run':'sample','actors':[actor]})
    assert store.get_order(oid)['status']=='pending'


def test_real_grant_cleanup_keeps_order_but_releases_capacity(db, monkeypatch):
    from utils import chat_sessions, configs
    from test_memory_fixture_support import prepared_memory_off
    import time
    monkeypatch.setattr(configs,'app_env','test')
    monkeypatch.setattr(configs,'max_shared_seeds_per_account',5)
    with store._connect() as conn:chat_sessions.migrate(conn)
    actor={'label':'D','email':'qa-d@acceptance.chatshare.test','password':'test-only'}
    resources.main({'action':'create','actors':[actor]})
    store.upsert_account('synthetic-acceptance-upstream',plan_type='plus',status='healthy')
    prepared_memory_off('synthetic-acceptance-upstream',now=int(time.time()))
    request={'action':'grant','run':'resource-test','actors':[actor],'tier':'plus','density':'shared'}
    first=resources.main(request)['actors'][0]
    assert first['entitlements'][0]['status']=='active'
    assert sum(not seat['released'] for seat in first['seats'])==1
    again=resources.main(request)['actors'][0]
    assert again['entitlements'][0]['entitlement_id']==first['entitlements'][0]['entitlement_id']
    cleaned=resources.main({**request,'action':'cleanup'})['actors'][0]
    assert all(seat['released'] for seat in cleaned['seats'])
    order=store.get_order(first['entitlements'][0]['source_order_id'])
    assert order['payment_method']=='acceptance-grant' and order['amount_minor']==0
    assert order['status']=='paid'
    assert all(e['status']!='active' for e in cleaned['entitlements'])
