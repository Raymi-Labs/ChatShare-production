"""Rule input boundaries and cross-campaign monetary/identity regressions."""
import json

import pytest

from test_promotions import DAY, HOUR, NOW, EMAIL, campaign, isolated, purchase, supply
from utils import promotions as promo, store


@pytest.mark.parametrize('rules', [
    {'welcome_hours': 1.5}, {'activation_days': True}, {'checkin_days': 0},
    {'checkin_limit': 366}, {'checkin_hours': '2'}, {'first_purchase_days': 0},
    {'first_purchase_enabled': 1}, {'milestones': []}, {'milestones': {'1': True}},
    {'milestones': {'1': 1.5}}, {'milestones': {1: 6}}, {'milestones': {'01': 6}},
    {'welcome_hours': 8761},
])
def test_rule_types_and_bounds_reject_without_writes(rules):
    with pytest.raises(promo.PromotionError):
        campaign(rules=rules)
    assert promo.list_campaigns() == []


@pytest.mark.parametrize('url', [
    'javascript:alert(1)', '//evil.test', 'data:text/html,hello',
    'https://user:pass@example.test/', 'https://@example.test/',
    'https://example.test\\@evil.test', 'https://example.test/\npath',
    'https://example.test:99999/', 'https://',
])
def test_unsafe_sources_fail_before_writes(url):
    with pytest.raises(promo.PromotionError):
        campaign(source_url=url)
    assert promo.list_campaigns() == []


def test_safe_source_and_isolated_rule_snapshot():
    row = campaign(rules={'checkin_hours': 4, 'milestones': {'1': 8}},
                   source_label='活动说明', source_url='https://example.test/event?q=1#join')
    state = promo.redeem(EMAIL, row['code'], now=NOW)
    rid = state['rewards'][0]['id']
    with store._connect() as conn:
        conn.execute('UPDATE promotion_campaigns SET rules_json=? WHERE id=?',
                     (json.dumps({**row['rules'], 'checkin_enabled': False}), row['id']))
    supply()
    promo.activate(EMAIL, rid, now=NOW)
    result = promo.checkin(EMAIL, campaign_id=row['id'], now=NOW)
    assert result['rules']['checkin_enabled']
    assert [(r['kind'], r['seconds']) for r in result['rewards']] == [
        ('welcome', 168 * HOUR), ('checkin', 4 * HOUR), ('milestone', 8 * HOUR)]
    assert result['campaign']['source_url'] == 'https://example.test/event?q=1#join'


def test_payment_reconciles_every_claim_with_snapshot_grace():
    first = campaign()
    second = campaign('SECOND', eligibility_group='second',
                      rules={'welcome_hours': 6, 'activation_days': 2})
    supply()
    for row in (first, second):
        state = promo.redeem(EMAIL, row['code'], now=NOW)
        reward = next(r for r in state['rewards'] if r['campaign_id'] == row['id'])
        promo.activate(EMAIL, reward['id'], now=NOW)
    purchase('all-claims-paid', paid_at=NOW + HOUR)
    end = store.get_order('all-claims-paid')['expires_at']
    with store._connect() as conn:
        rows = conn.execute('''SELECT c.campaign_id,r.status,r.remaining_seconds,r.activate_before
            FROM promotion_rewards r JOIN promotion_claims c ON c.id=r.claim_id''').fetchall()
    assert rows == [(first['id'], 'paused', 167 * HOUR, end + 7 * DAY),
                    (second['id'], 'paused', 6 * HOUR, end + 2 * DAY)]
    assert all(r['blocked_by_paid'] for r in promo.state(EMAIL, now=NOW + HOUR)['rewards'])


def test_new_claim_after_old_expiry_advances_user_tier_generation():
    first = campaign(rules={'welcome_hours': 1, 'checkin_enabled': False})
    supply()
    old = promo.redeem(EMAIL, first['code'], now=NOW)['rewards'][0]
    old = promo.activate(EMAIL, old['id'], now=NOW)['rewards'][0]
    second = campaign('LATER', eligibility_group='later', rules={'welcome_hours': 2})
    state = promo.redeem(EMAIL, second['code'], now=NOW + HOUR)
    new = next(r for r in state['rewards'] if r['campaign_id'] == second['id'])
    supply(now=NOW + HOUR)
    active = promo.activate(EMAIL, new['id'], now=NOW + HOUR)
    new = next(r for r in active['rewards'] if r['id'] == new['id'])
    assert new['generation'] == old['generation'] + 1
    assert promo.state(EMAIL, now=NOW + HOUR)['campaign']['id'] == second['id']
    uid = store.get_user_auth(EMAIL)['user_id']
    with store._connect() as conn:
        assert promo.live(conn, uid, 'promotion-plus', NOW + HOUR).generation == new['generation']


def test_first_purchase_chooses_first_applicable_not_first_claim():
    first = campaign(rules={'first_purchase_enabled': False})
    second = campaign('ELIGIBLE', eligibility_group='eligible')
    promo.redeem(EMAIL, first['code'], now=NOW)
    claim = promo.redeem(EMAIL, second['code'], now=NOW + 1)['claim']
    purchase('applicable-only', paid_at=NOW + 2)
    with store._connect() as conn:
        assert conn.execute('SELECT claim_id,seconds FROM promotion_purchase_bonuses').fetchall() == [
            (claim['id'], 3 * DAY)]


def test_private_id_alone_does_not_expose_unowned_activity():
    row = campaign(public=False)
    assert promo.state(EMAIL, campaign_id=row['id'], now=NOW)['campaign'] is None
    preview = promo.state(EMAIL, code=row['code'], now=NOW)
    assert preview['campaign']['id'] == row['id'] and preview['eligible']


def test_recovered_old_mount_cannot_restore_an_obsolete_generation():
    from test_promotion_ledger import fleet
    first = campaign(rules={'welcome_hours': 6})
    supply()
    old = promo.redeem(EMAIL, first['code'], now=NOW)['rewards'][0]
    old = promo.activate(EMAIL, old['id'], now=NOW)['rewards'][0]
    store.upsert_account('synthetic-plus', plan_type='plus', status='unhealthy')
    second = campaign('REPLACEMENT', eligibility_group='replacement', rules={'welcome_hours': 2})
    state = promo.redeem(EMAIL, second['code'], now=NOW)
    reward = next(r for r in state['rewards'] if r['campaign_id'] == second['id'])
    replacement = fleet('replacement')
    promo.activate(EMAIL, reward['id'], now=NOW)
    store.upsert_account('synthetic-plus', plan_type='plus', status='healthy')
    uid = store.get_user_auth(EMAIL)['user_id']
    with store._connect() as conn:
        live = promo.live(conn, uid, 'promotion-plus', NOW)
        assert live.account_id == replacement and live.generation == old['generation'] + 1
        assert promo.live(conn, uid, 'promotion-plus', NOW + 2 * HOUR) is None
