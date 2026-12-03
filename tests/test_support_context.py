"""Read-only support snapshots preserve boundaries for damaged legacy records."""
import pytest
from utils import store, support_context


@pytest.fixture
def owner(db):
    email='support-unit@example.test'
    store.create_user_with_trial(email,password_hash='synthetic',seed='support-unit',status='active',trial_tier='plus',trial_total=3)
    return email


def test_support_snapshot_is_read_only_and_orders_by_event_time(owner):
    for oid,stamp in [('newly-inserted-old-event',10),('oldest-inserted-new-event',30),('middle-event',20)]:
        store.create_order(oid,owner,'plus-shared-1d','2')
        with store._connect() as conn:
            conn.execute('UPDATE orders SET created_at=? WHERE order_id=?',(stamp,oid))
    with store._connect() as conn:
        before=list(conn.iterdump())
    result=support_context.snapshot(owner)
    assert [r['created_at'] for r in result['orders']]==[30,20,10]
    with store._connect() as conn:
        assert list(conn.iterdump())==before


def test_legacy_malformed_time_is_omitted_and_unknown_state_is_not_raw_text(owner):
    store.create_order('safe-order',owner,'plus-shared-1d','2')
    store.create_order('invalid-time',owner,'plus-shared-1d','2')
    with store._connect() as conn:
        conn.execute('UPDATE orders SET status=? WHERE order_id=?',('private upstream error','safe-order'))
        conn.execute('UPDATE orders SET created_at=? WHERE order_id=?',('not-a-time','invalid-time'))
    rows=support_context.snapshot(owner)['orders']
    assert len(rows)==1 and rows[0]['order_id']=='safe-order' and rows[0]['status']=='unknown'


@pytest.mark.parametrize('email',[None,''])
def test_missing_owner_never_means_all_users(owner,email):
    with pytest.raises(ValueError):
        support_context.snapshot(email)
