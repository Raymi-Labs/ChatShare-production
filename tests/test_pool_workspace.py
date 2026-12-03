"""PUX acceptance: real inventory facts, orthogonal facets, evidence freshness."""
import json
import time

import pytest

from test_pool_inventory import account, purchase
from utils import pool_inventory, promotion_pool, store
from gateway.admin_inventory import view


@pytest.fixture(autouse=True)
def environment(db, monkeypatch):
    from utils import configs, import_qualification
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    monkeypatch.setattr(configs, 'app_env', 'test')
    with store._connect() as conn:
        import_qualification.migrate(conn)


def test_welfare_is_not_unsold_paid_vehicle():
    token = account('benefit')
    aid = store.get_account(token)['account_id']
    promotion_pool.set_purpose(aid, 'benefits')
    row = view({'purpose': 'benefits'})['rows'][0]
    assert row['pool_purpose'] == 'benefits'
    assert row['vehicle'] == 'na'
    assert row['accepts_new'] is True
    assert row['offers'] == []
    supply = view({})['supply'][0]
    assert supply['benefits'] == 1 and supply['paid'] == 0 and supply['idle'] == 0
    assert all(o['potential'] == 0 for o in supply['offers'])


def test_health_remains_separate_from_pause_and_physical_capacity():
    token = account('paused')
    purchase('occupant@example.test')
    pool_inventory.control(store.get_account(token)['account_id'], 'pause')
    row = view({'health': 'healthy', 'admission': 'paused', 'occupancy': 'vacant'})['rows'][0]
    assert row['physical_vacant'] == 2 and row['vacant'] == 0
    assert row['health_reasons'] == []
    assert view({'admission': 'ready'})['total'] == 0


def test_multiselect_facets_are_or_within_and_between_and_count_before_paging():
    for i in range(22):
        account('plus'+str(i))
    account('pro', 'pro')
    account('free', 'free')
    result = view({'plan': 'plus,pro', 'purpose': 'paid', 'size': '20', 'page': '2'})
    assert result['total'] == 23 and len(result['rows']) == 3
    assert len(result['all_ids']) == 23
    # Facet counts ignore their own dimension, retain all other conditions.
    options = {o['value']: o['count'] for o in result['facets']['plan']}
    assert options['plus'] == 22 and options['pro'] == 1 and options['free'] == 0
    assert 'plan=plus%2Cpro' in result['previous']
    assert view({'plan': 'pro', 'purpose': 'free'})['total'] == 0


def test_dynamic_unknown_reason_is_searchable_and_recovery_keeps_history():
    token = account('novel')
    initial = store.get_account_snapshot(token=token)
    store.set_account_status(token, 'unhealthy')
    pool_inventory.record_diagnostic(initial, {'result': 'failed', 'reason': 'new_protocol_gate'}, 200)
    failed = view({})
    row = failed['rows'][0]
    reason = next(r for r in row['health_reasons'] if r['code'] == 'new_protocol_gate')
    assert reason['source'] == 'diagnostic'
    assert view({'health': reason['key']})['total'] == 1
    pool_inventory.record_diagnostic(initial, {'result': 'passed', 'reason': 'ok'}, 201)
    store.set_account_status(token, 'healthy')
    recovered = view({})
    assert recovered['rows'][0]['health_reasons'] == []
    assert next(r for r in recovered['health_history'] if r['key'] == reason['key'])['count'] == 0
    assert view({'health': reason['key']})['total'] == 0


def test_new_credential_never_inherits_old_failed_qualification():
    token = account('rotated')
    row = store.get_account_snapshot(token=token)
    with store._connect() as conn:
        conn.execute("INSERT INTO import_qualification_items(batch_id,item_index,account_id,credential_version,expected_json,state,reason,checked_at) VALUES('old',0,?,?, '{}','rejected','invalid_credential',100)", (row['account_id'], row['credential_version']))
        conn.execute("UPDATE accounts SET credential_version=credential_version+1,status='unhealthy' WHERE token=?", (token,))
        conn.commit()
    result = view({})['rows'][0]
    assert result['health_label'] != '入池检测失败'
    assert not any(r['code'] == 'invalid_credential' for r in result['health_reasons'])


def test_quota_and_optional_probe_failure_do_not_become_health_errors():
    token = account('quota')
    now = int(time.time())
    dims = store.get_probe_dimensions(token)
    dims['dimensions'].update(capabilities={'status': 'failed', 'reason': 'capability_exhausted'},
                              service={'status': 'unknown', 'reason': 'upstream_timeout'})
    store.set_probe_dimensions(token, json.dumps(dims), now)
    row = view({})['rows'][0]
    assert row['health'] == 'healthy'
    assert row['health_reasons'] == []
    assert not any('capability' in r['value'] for r in view({})['facets']['health'])


def test_no_secrets_in_dynamic_reason_options():
    token = account('secret')
    store.set_account_status(token, 'unhealthy')
    pool_inventory.record_diagnostic(store.get_account_snapshot(token=token), {
        'result': 'failed', 'reason': 'https://user:password@proxy.example/ sess-private <script>alert(1)</script>'}, 200)
    data = view({})
    options = json.dumps(data['facets']['health']) + json.dumps(data['health_history'])
    assert all(secret not in options for secret in ('password', 'proxy.example', 'sess-private', '<script>'))
    assert data['rows'][0]['health_reasons']  # Still explain that evidence is unavailable.


def test_occupancy_subfilters_intersect_and_archived_clears_admission():
    token = account('held')
    purchase('holding@example.test')
    with store._connect() as conn:
        now = int(time.time())
        conn.execute('UPDATE orders SET expires_at=?,service_start_at=?', (now-60, now-30*86400-60))
        conn.commit()
    assert view({'occupancy': 'vacant', 'claims': 'holding'})['total'] == 1
    assert view({'occupancy': 'full', 'claims': 'holding'})['total'] == 0
    empty = account('archived')
    pool_inventory.control(store.get_account(empty)['account_id'], 'archive')
    result = view({'state': 'archived', 'admission': 'ready'})
    assert result['total'] == 1 and result['query']['admission'] == ''


def test_mount_range_requires_valid_bounds_and_mount_purpose():
    account('a')
    for params in ({'mount_min': '-1'}, {'purpose': 'benefits', 'mount_min': '3', 'mount_max': '2'},
                   {'mount_min': '0'}, {'purpose': 'benefits', 'mount_min': 'not-a-number'}):
        with pytest.raises(ValueError):
            view(params)


def test_group_and_tag_are_additional_intersections_and_empty_group_is_queryable():
    first = account('tagged')
    account('ungrouped')
    from utils.antiban.concurrency import anon_id
    with store._connect() as conn:
        conn.execute('UPDATE accounts SET group_name=? WHERE token=?', ('group-a', first))
        conn.commit()
    store.set_meta('pool.account_tags.v1', json.dumps({anon_id(first): ['campaign']}))
    assert view({'group': 'group-a', 'tag': 'campaign'})['total'] == 1
    assert view({'group': 'group-a', 'tag': 'missing'})['total'] == 0
    assert view({'group': '__none__'})['total'] == 1


def test_pro_lite_has_no_pro_supply_and_no_formal_offers():
    account('lite', 'prolite')
    row = view({'plan': 'prolite'})['rows'][0]
    assert row['offers'] == [] and not row['accepts_new']
    assert view({'plan': 'pro'})['total'] == 0
    assert next(s for s in view({})['supply'] if s['tier'] == 'pro')['accounts'] == 0


def test_non_web_failure_and_multiple_reasons_count_accounts_once():
    token = account('credential-expired')
    store.set_account_status(token, 'unhealthy')
    now = int(time.time())
    dims = store.get_probe_dimensions(token)
    dims['dimensions'].update(credential={'status': 'failed', 'reason': 'token_expired'},
                              service={'status': 'failed', 'reason': 'session_expired'})
    store.set_probe_dimensions(token, json.dumps(dims), now)
    reasons = view({})['rows'][0]['health_reasons']
    keys = ','.join(r['key'] for r in reasons)
    assert {r['code'] for r in reasons} == {'token_expired', 'session_expired'}
    assert view({'health': keys})['total'] == 1
    # Both error types remain searchable in history after successful recovery.
    dims['dimensions'].update(credential={'status': 'ok', 'reason': 'ok'}, service={'status': 'ok', 'reason': 'ok'})
    store.set_account_status(token, 'healthy')
    store.set_probe_dimensions(token, json.dumps(dims), now+1)
    assert view({'health': keys})['total'] == 0
    assert {r['code'] for r in view({})['health_history']} >= {'token_expired', 'session_expired'}


def test_free_and_test_mounts_are_searchable_without_formal_occupancy():
    token = account('free-a', 'free')
    aid = store.get_account(token)['account_id']
    email = 'mount-user@example.test'
    store.create_user_with_trial(email, password_hash='synthetic', seed='mount-user', status='active', trial_tier='plus', trial_total=0)
    uid = store.get_user_auth(email)['user_id']
    store.set_meta('chat.free-access.v1:' + uid, json.dumps({'account_id': aid, 'generation': 1}))
    result = view({'q': email, 'purpose': 'free', 'occupancy': 'occupied'})
    assert result['total'] == 1
    assert result['rows'][0]['mounts'] == 1 and result['rows'][0]['used'] == 0
    assert view({'purpose': 'free', 'occupancy': 'empty'})['total'] == 0


def test_purpose_preview_does_not_write_and_commit_rechecks_occupancy():
    from gateway.admin_inventory import purpose_preview
    from utils.promotions import PromotionError
    token = account('purpose-preview')
    aid = store.get_account(token)['account_id']
    preview = purpose_preview(aid, 'benefits')
    assert preview['before'] == {'paid': 1, 'benefits': 0}
    assert preview['after'] == {'paid': 0, 'benefits': 1}
    with store._connect() as conn:
        assert promotion_pool.purpose(conn, aid) == 'paid'
    purchase('preview-race@example.test')
    with pytest.raises(PromotionError, match='正式'):
        promotion_pool.set_purpose(aid, 'benefits', expected_purpose=preview['expected_purpose'])
    with store._connect() as conn:
        assert promotion_pool.purpose(conn, aid) == 'paid'


def test_purpose_commit_rejects_changed_preview_and_cannot_adjust_free():
    from gateway.admin_inventory import purpose_preview
    from utils.promotions import PromotionError
    token = account('purpose-race')
    aid = store.get_account(token)['account_id']
    preview = purpose_preview(aid, 'benefits')
    promotion_pool.set_purpose(aid, 'benefits')
    with pytest.raises(PromotionError, match='用途已变化'):
        promotion_pool.set_purpose(aid, 'benefits', expected_purpose=preview['expected_purpose'])
    free = account('no-purpose', 'free')
    with pytest.raises(PromotionError, match='只能调整'):
        purpose_preview(store.get_account(free)['account_id'], 'benefits')


def test_inventory_reuses_one_read_snapshot_without_caching_next_request(monkeypatch):
    from utils.antiban import protection, state
    for i in range(30):
        account('snapshot-' + str(i))
    original, connections = store._connect, []
    def connect():
        connections.append(1)
        return original()
    monkeypatch.setattr(store, '_connect', connect)
    first = view({})
    assert first['total'] == 30
    assert len(connections) < 10
    token = 'sess-inventory-snapshot-0'
    state.write(token, 'features', {'manual_reason': 'cf_challenge'})
    second = view({})
    assert next(r for r in second['rows'] if r['id'] == store.get_account(token)['account_id'])['protection']['manual']
    protection.recover(token)
    third = view({})
    assert not next(r for r in third['rows'] if r['id'] == store.get_account(token)['account_id'])['protection']['manual']


def test_broken_tags_do_not_hide_accounts_or_claim_no_tags():
    from gateway.admin_pool import TAGS_META_KEY
    account('readable-account')
    store.set_meta(TAGS_META_KEY, '{bad')
    data = view({})
    assert data['total'] == 1 and data['sources']['tags'] is False
    assert data['rows'][0]['tags_available'] is False
    assert view({'tag':'__none__'})['total'] == 0


def test_active_reward_blocks_both_archive_and_delete():
    from utils import promotions
    from gateway import admin_pool
    from fastapi import HTTPException
    token = account('reward-holder')
    aid = store.get_account(token)['account_id']
    promotion_pool.set_purpose(aid, 'benefits')
    now = int(time.time())
    email = 'reward-holder@example.test'
    store.create_user_with_trial(email, password_hash='synthetic', seed='reward-holder', status='active', trial_tier='plus', trial_total=0)
    campaign = promotions.create_campaign('retire-test', code='RETIRE-TEST', starts_at=now-1, ends_at=now+86400, now=now)
    promotions.set_campaign_status(campaign['id'], 'active', now=now)
    reward = promotions.redeem(email, 'RETIRE-TEST', now=now)['rewards'][0]
    promotions.activate(email, reward['id'], now=now)
    with pytest.raises(ValueError, match='福利'):
        pool_inventory.control(aid, 'archive')
    with pytest.raises(HTTPException) as exc:
        admin_pool._soft_delete_one(token)
    assert exc.value.status_code == 409
    assert store.get_account(token)


def test_fleet_root_error_survives_missing_dimensions_and_rotation_excludes_it():
    from utils import pool_health_evidence
    token = account('fleet-verdict')
    row = store.get_account_snapshot(token=token)
    store.set_account_status(token, 'unhealthy')
    pool_health_evidence.record_verdict(row, {'status':'unhealthy', 'reason':'token_expired', 'checked_at':int(time.time())})
    failed = view({'health':'fleet:token_expired'})
    assert failed['total'] == 1
    with store._connect() as conn:
        conn.execute('UPDATE accounts SET credential_version=credential_version+1 WHERE token=?', (token,))
    assert view({'health':'fleet:token_expired'})['total'] == 0
    assert any(e['key']=='fleet:token_expired' for e in view({})['health_history'])


def test_recovered_root_verdict_is_not_reused_for_a_later_fault():
    from utils import pool_health_evidence
    token = account('fleet-recovery')
    row = store.get_account_snapshot(token=token)
    now = int(time.time())
    store.set_account_status(token, 'unhealthy')
    pool_health_evidence.record_verdict(row, {'status':'unhealthy', 'reason':'token_expired', 'checked_at':now})
    assert view({'health':'fleet:token_expired'})['total'] == 1
    store.set_account_status(token, 'healthy')
    pool_health_evidence.record_verdict(row, {'status':'healthy', 'reason':'ok', 'checked_at':now + 1})
    store.set_account_status(token, 'unhealthy')
    assert view({'health':'fleet:token_expired'})['total'] == 0
    assert any(e['key']=='fleet:token_expired' for e in view({})['health_history'])
