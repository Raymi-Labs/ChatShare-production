"""BEN-AC compatibility promises at the public promotion API and migration seam."""
import sqlite3

import pytest

from test_promotions import (
    DAY, EMAIL, HOUR, NOW, campaign, isolated, purchase, retry, supply, user,
)
from utils import promotions as promo, store


def reward_for(state, campaign_id):
    return next(r for r in state['rewards']
                if r['campaign_id'] == campaign_id and r['kind'] == 'welcome')


def ledger():
    with store._connect() as conn:
        return {table: conn.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall()
                for table in ('promotion_claims', 'promotion_rewards',
                              'promotion_signins', 'promotion_purchase_bonuses')}


def test_same_eligibility_group_cannot_stack_different_channel_codes():
    first = campaign('CHANNEL-A', eligibility_group='newcomer')
    second = campaign('CHANNEL-B', eligibility_group='newcomer')
    promo.redeem(EMAIL, first['code'], now=NOW)
    before = ledger()
    with pytest.raises(promo.PromotionError):
        promo.redeem(EMAIL, second['code'], now=NOW + 1)
    assert ledger() == before
    preview = promo.state(EMAIL, code=second['code'], now=NOW + 1)
    assert not preview['eligible']
    assert len(preview['claims']) == 1


def test_independent_group_adds_claim_without_rewriting_old_ledger():
    first = campaign()
    promo.redeem(EMAIL, first['code'], now=NOW)
    supply()
    promo.activate(EMAIL, promo.state(EMAIL, now=NOW)['rewards'][0]['id'], now=NOW)
    promo.checkin(EMAIL, now=NOW)
    before = ledger()
    second = campaign('RETURNING', eligibility_group='returning-september')
    promo.redeem(EMAIL, second['code'], now=NOW + 1)
    after = ledger()
    for table, rows in before.items():
        assert all(row in after[table] for row in rows), table
    state = promo.state(EMAIL, campaign_id=first['id'], now=NOW + 1)
    assert state['claim']['id'] == before['promotion_claims'][0][0]
    assert {c['campaign_id'] for c in state['claims']} == {first['id'], second['id']}
    assert {r['campaign_id'] for r in state['rewards']} == {first['id'], second['id']}


def test_custom_pro_welcome_rules_drive_actual_duration_and_deadline():
    row = campaign(rules={'welcome_tier': 'pro', 'welcome_hours': 12,
                          'activation_days': 2})
    state = promo.redeem(EMAIL, row['code'], now=NOW)
    reward = state['rewards'][0]
    assert reward['tier'] == 'pro' and reward['seconds'] == 12 * HOUR
    assert reward['activate_before'] == NOW + 2 * DAY
    assert state['claim']['activation_deadline'] == NOW + 2 * DAY
    assert state['rules']['welcome_hours'] == 12
    supply(now=NOW + HOUR)
    promo.activate(EMAIL, reward['id'], now=NOW + HOUR)
    active = promo.state(EMAIL, now=NOW + HOUR)['rewards'][0]
    assert active['expires_at'] == NOW + 13 * HOUR


def test_disabled_checkin_rejects_write_without_issuing_rewards():
    row = campaign(rules={'checkin_enabled': False})
    state = promo.redeem(EMAIL, row['code'], now=NOW)
    supply()
    promo.activate(EMAIL, state['rewards'][0]['id'], now=NOW)
    before = ledger()
    assert not promo.state(EMAIL, now=NOW)['can_checkin']
    with pytest.raises(promo.PromotionError):
        promo.checkin(EMAIL, campaign_id=row['id'], now=NOW)
    assert ledger() == before


def test_disabled_first_purchase_rule_never_adds_payment_bonus():
    row = campaign(rules={'first_purchase_enabled': False})
    promo.redeem(EMAIL, row['code'], now=NOW)
    assert not promo.state(EMAIL, now=NOW)['first_purchase']['eligible']
    purchase('disabled-bonus', paid_at=NOW + 1)
    order = store.get_order('disabled-bonus')
    assert order['expires_at'] - order['service_start_at'] == 30 * DAY
    assert ledger()['promotion_purchase_bonuses'] == []


def test_all_audience_allows_paid_user_but_keeps_reward_queued():
    purchase('already-paid')
    row = campaign(audience='all', eligibility_group='members')
    state = promo.redeem(EMAIL, row['code'], now=NOW + 1)
    reward = state['rewards'][0]
    assert reward['blocked_by_paid'] is True
    supply()
    retry(promo.activate, EMAIL, reward['id'], now=NOW + 1)
    queued = promo.state(EMAIL, now=NOW + 1)['rewards'][0]
    assert queued['started_at'] is None
    assert queued['remaining_seconds'] == 168 * HOUR
    assert queued['activate_before'] > store.get_order('already-paid')['expires_at']
    assert not promo.state(EMAIL, now=NOW + 1)['entries']
    later = store.get_order('already-paid')['expires_at'] + 1
    supply(now=later)
    promo.activate(EMAIL, reward['id'], now=later)
    resumed = promo.state(EMAIL, now=later)['rewards'][0]
    assert resumed['expires_at'] == later + 168 * HOUR


def test_code_preview_exposes_hidden_campaign_without_starting_or_claiming():
    public = campaign()
    hidden = campaign('HIDDEN', public=False, eligibility_group='special')
    baseline = promo.state(EMAIL, now=NOW)
    assert public['id'] in {c['id'] for c in baseline['campaigns']}
    assert hidden['id'] not in {c['id'] for c in baseline['campaigns']}
    before = ledger()
    preview = promo.state(EMAIL, code=hidden['code'], now=NOW)
    assert preview['campaign']['id'] == hidden['id']
    assert hidden['id'] in {c['id'] for c in preview['campaigns']}
    assert preview['eligible'] and not preview['participating']
    assert preview['claim'] is None and preview['rewards'] == []
    assert ledger() == before


def test_selected_campaign_keeps_all_rewards_and_owned_entries_visible():
    first = campaign()
    promo.redeem(EMAIL, first['code'], now=NOW)
    supply()
    promo.activate(EMAIL, promo.state(EMAIL, now=NOW)['rewards'][0]['id'], now=NOW)
    second = campaign('PRO-EVENT', eligibility_group='pro-event',
                      rules={'welcome_tier': 'pro', 'welcome_hours': 6})
    promo.redeem(EMAIL, second['code'], now=NOW + 1)
    current = promo.state(EMAIL, campaign_id=first['id'], now=NOW + 1)
    promo.activate(EMAIL, reward_for(current, second['id'])['id'], now=NOW + 1)
    for selected in (first, second):
        state = promo.state(EMAIL, campaign_id=selected['id'], now=NOW + 1)
        assert state['campaign']['id'] == selected['id']
        assert {r['campaign_id'] for r in state['rewards']} == {first['id'], second['id']}
        assert all(r['campaign_name'] for r in state['rewards'])
        assert {e['tier'] for e in state['entries']} == {'plus', 'pro'}


def test_cross_campaign_same_tier_activation_preserves_running_identity():
    first = campaign()
    promo.redeem(EMAIL, first['code'], now=NOW)
    supply()
    promo.activate(EMAIL, promo.state(EMAIL, now=NOW)['rewards'][0]['id'], now=NOW)
    original = promo.state(EMAIL, now=NOW)['rewards'][0]
    second = campaign('EXTRA', eligibility_group='extra', rules={'welcome_hours': 6})
    promo.redeem(EMAIL, second['code'], now=NOW + 1)
    new = reward_for(promo.state(EMAIL, now=NOW + 1), second['id'])
    promo.activate(EMAIL, new['id'], now=NOW + 1)
    state = promo.state(EMAIL, now=NOW + 1)
    old = next(r for r in state['rewards'] if r['id'] == original['id'])
    appended = reward_for(state, second['id'])
    assert old == original
    assert appended['started_at'] == original['expires_at']
    assert appended['expires_at'] == original['expires_at'] + 6 * HOUR
    assert (appended['account_id'], appended['generation']) == (
        original['account_id'], original['generation'])


def test_two_campaigns_have_independent_daily_checkins():
    first = campaign()
    second = campaign('SECOND', eligibility_group='second')
    supply()
    for row in (first, second):
        promo.redeem(EMAIL, row['code'], now=NOW)
        state = promo.state(EMAIL, campaign_id=row['id'], now=NOW)
        promo.activate(EMAIL, reward_for(state, row['id'])['id'], now=NOW)
    promo.checkin(EMAIL, campaign_id=first['id'], now=NOW)
    assert promo.state(EMAIL, campaign_id=second['id'], now=NOW)['signins'] == []
    promo.checkin(EMAIL, campaign_id=second['id'], now=NOW)
    before = ledger()
    retry(promo.checkin, EMAIL, campaign_id=first['id'], now=NOW)
    assert ledger() == before
    for row in (first, second):
        state = promo.state(EMAIL, campaign_id=row['id'], now=NOW)
        assert len(state['signins']) == 1
        assert not state['can_checkin']
        assert sum(r['seconds'] for r in state['rewards']
                   if r['campaign_id'] == row['id'] and r['kind'] == 'checkin') == 2 * HOUR


def test_other_verified_user_cannot_activate_or_see_owned_rewards():
    row = campaign()
    promo.redeem(EMAIL, row['code'], now=NOW)
    other = user('other-benefits@example.test')
    own = promo.redeem(other, row['code'], now=NOW)
    reward = promo.state(EMAIL, now=NOW)['rewards'][0]
    supply()
    before = ledger()
    with pytest.raises(promo.PromotionError):
        promo.activate(other, reward['id'], now=NOW)
    assert ledger() == before
    assert reward['id'] not in {r['id'] for r in own['rewards']}


def test_paused_old_code_preserves_active_rewards_and_rejects_new_claims():
    row = campaign()
    promo.redeem(EMAIL, row['code'], now=NOW)
    supply()
    promo.activate(EMAIL, promo.state(EMAIL, now=NOW)['rewards'][0]['id'], now=NOW)
    before = promo.state(EMAIL, now=NOW)
    promo.set_campaign_status(row['id'], 'paused', now=NOW)
    after = promo.state(EMAIL, now=NOW)
    assert after['rewards'] == before['rewards']
    assert after['entries'] == before['entries'] and after['entries']
    with pytest.raises(promo.PromotionError):
        promo.redeem(user('paused-code@example.test'), row['code'], now=NOW)


def test_multiple_applicable_campaigns_award_first_purchase_only_once():
    first = campaign()
    second = campaign('LATER', eligibility_group='later')
    first_claim = promo.redeem(EMAIL, first['code'], now=NOW)['claim']['id']
    promo.redeem(EMAIL, second['code'], now=NOW + 1)
    receipt = purchase('multi-bonus', paid_at=NOW + 2)
    store.settle_verified_payment(receipt, now=NOW + 3)
    with store._connect() as conn:
        assert conn.execute('SELECT order_id,claim_id,seconds FROM promotion_purchase_bonuses').fetchall() == [
            ('multi-bonus', first_claim, 3 * DAY)]
    order = store.get_order('multi-bonus')
    assert order['expires_at'] - order['service_start_at'] == 33 * DAY


@pytest.mark.parametrize('pro_context', ['running', 'not_started', 'paid'])
def test_third_checkin_pro_milestone_respects_existing_service(pro_context):
    """BEN-FLOW-04.6: append running Pro; otherwise keep the newly earned time."""
    daily = campaign()
    initial = promo.redeem(EMAIL, daily['code'], now=NOW)
    supply(now=NOW)
    promo.activate(EMAIL, initial['rewards'][0]['id'], now=NOW)
    original_pro = None
    if pro_context in ('running', 'paid'):
        pro_campaign = campaign('PRO-RUNNING', eligibility_group='pro-running',
                                rules={'welcome_tier': 'pro', 'welcome_hours': 168})
        promo.redeem(EMAIL, pro_campaign['code'], now=NOW)
        pro_reward = reward_for(promo.state(EMAIL, now=NOW), pro_campaign['id'])
        promo.activate(EMAIL, pro_reward['id'], now=NOW)
        original_pro = reward_for(promo.state(EMAIL, now=NOW), pro_campaign['id'])
    for day in (0, 1):
        supply(now=NOW + day * DAY)
        promo.checkin(EMAIL, campaign_id=daily['id'], now=NOW + day * DAY)
    if pro_context == 'paid':
        purchase('pro-before-milestone', tier='pro', paid_at=NOW + DAY + HOUR)
    third_at = NOW + 2 * DAY
    supply(now=third_at)
    result = promo.checkin(EMAIL, campaign_id=daily['id'], now=third_at)
    milestones = [r for r in result['rewards']
                  if r['campaign_id'] == daily['id'] and r['kind'] == 'milestone']
    assert len(milestones) == 1
    earned = milestones[0]
    assert earned['tier'] == 'pro' and earned['seconds'] == 6 * HOUR
    assert len(result['signins']) == 3
    if pro_context == 'running':
        assert earned['status'] == 'active'
        assert earned['started_at'] == original_pro['expires_at']
        assert earned['expires_at'] == original_pro['expires_at'] + 6 * HOUR
        assert (earned['account_id'], earned['generation']) == (
            original_pro['account_id'], original_pro['generation'])
        entry = next(e for e in result['entries'] if e['tier'] == 'pro')
        assert entry['expires_at'] == earned['expires_at']
        prior = next(r for r in result['rewards'] if r['id'] == original_pro['id'])
        assert prior['expires_at'] == original_pro['expires_at']
    else:
        assert earned['status'] == 'pending'
        assert earned['started_at'] is None and earned['expires_at'] is None
        assert earned['remaining_seconds'] == 6 * HOUR
        assert not any(e['tier'] == 'pro' for e in result['entries'])
        assert earned['blocked_by_paid'] is (pro_context == 'paid')
        if pro_context == 'paid':
            assert not any(r['tier'] == 'pro' and r['status'] == 'active' for r in result['rewards'])
            later = promo.state(EMAIL, campaign_id=daily['id'], now=third_at + HOUR)
            retained = next(r for r in later['rewards'] if r['id'] == earned['id'])
            assert retained['remaining_seconds'] == 6 * HOUR
    before = ledger()
    retry(promo.checkin, EMAIL, campaign_id=daily['id'], now=third_at)
    assert ledger() == before, 'A repeated third check-in must not append another six hours.'


@pytest.mark.parametrize('rules', [
    {'welcome_hours': -1}, {'welcome_hours': True}, {'welcome_tier': 'free'},
    {'checkin_enabled': 'false'}, {'unrecognized_rule': 1},
])
def test_invalid_rules_fail_before_creating_campaign(rules):
    with pytest.raises(promo.PromotionError):
        campaign(rules=rules)
    assert promo.list_campaigns() == []


def test_legacy_schema_migration_preserves_rows_and_is_idempotent(tmp_path):
    """Build the actual previous schema, independently of the current initializer."""
    with sqlite3.connect(tmp_path / 'legacy-promotions.db') as conn:
        conn.executescript('''
            CREATE TABLE promotion_campaigns (
                id TEXT PRIMARY KEY,name TEXT NOT NULL,code TEXT UNIQUE NOT NULL,
                status TEXT NOT NULL,starts_at INTEGER NOT NULL,ends_at INTEGER NOT NULL,
                max_claims INTEGER,created_at INTEGER NOT NULL);
            CREATE TABLE promotion_claims (
                id TEXT PRIMARY KEY,user_id TEXT UNIQUE NOT NULL,campaign_id TEXT NOT NULL,
                redeemed_at INTEGER NOT NULL,started_at INTEGER,activation_deadline INTEGER NOT NULL,
                checkin_deadline INTEGER);
            CREATE TABLE promotion_rewards (
                id TEXT PRIMARY KEY,claim_id TEXT NOT NULL,tier TEXT NOT NULL,kind TEXT NOT NULL,
                seconds INTEGER NOT NULL,remaining_seconds INTEGER NOT NULL,created_at INTEGER NOT NULL,
                activate_before INTEGER NOT NULL,started_at INTEGER,expires_at INTEGER,
                status TEXT NOT NULL,account_id TEXT,generation INTEGER NOT NULL DEFAULT 1,
                activated_at INTEGER);
            CREATE TABLE promotion_signins (
                claim_id TEXT NOT NULL,date TEXT NOT NULL,created_at INTEGER NOT NULL,
                PRIMARY KEY(claim_id,date));
            CREATE TABLE promotion_purchase_bonuses (
                order_id TEXT PRIMARY KEY,claim_id TEXT NOT NULL,seconds INTEGER NOT NULL,
                created_at INTEGER NOT NULL);
        ''')
        conn.execute('INSERT INTO promotion_campaigns VALUES(?,?,?,?,?,?,?,?)',
                     ('old-campaign', '历史群活动', 'OLD', 'paused', NOW - DAY, NOW + 60 * DAY, None, NOW - DAY))
        conn.execute('INSERT INTO promotion_claims VALUES(?,?,?,?,?,?,?)',
                     ('old-claim', 'old-user', 'old-campaign', NOW, NOW + 1, NOW + 7 * DAY, NOW + 14 * DAY))
        conn.execute('INSERT INTO promotion_rewards VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                     ('old-reward', 'old-claim', 'plus', 'welcome', 168 * HOUR, 167 * HOUR,
                      NOW, NOW + 7 * DAY, NOW + 1, NOW + 168 * HOUR + 1, 'active', 'old-account', 4, NOW + 1))
        conn.execute('INSERT INTO promotion_signins VALUES(?,?,?)', ('old-claim', '2026-09-23', NOW + 2))
        conn.execute('INSERT INTO promotion_purchase_bonuses VALUES(?,?,?,?)',
                     ('old-order', 'old-claim', 3 * DAY, NOW + 3))
        tables = ['promotion_campaigns', 'promotion_claims', 'promotion_rewards',
                  'promotion_signins', 'promotion_purchase_bonuses']
        old_columns = {t: [r[1] for r in conn.execute(f'PRAGMA table_info({t})')] for t in tables}
        before = {t: conn.execute(f'SELECT * FROM {t}').fetchall() for t in tables}
        promo.migrate(conn)
        for table in tables:
            fields = ','.join(old_columns[table])
            assert conn.execute(f'SELECT {fields} FROM {table}').fetchall() == before[table]
        assert 'eligibility_group' in {r[1] for r in conn.execute('PRAGMA table_info(promotion_claims)')}
        assert conn.execute('SELECT eligibility_group FROM promotion_claims').fetchone() == ('newcomer',)
        migrated = {t: conn.execute(f'SELECT * FROM {t}').fetchall() for t in tables}
        promo.migrate(conn)
        assert {t: conn.execute(f'SELECT * FROM {t}').fetchall() for t in tables} == migrated
        # The obsolete UNIQUE(user_id) must actually be gone, not merely hidden by API code.
        campaign_columns = [r[1] for r in conn.execute('PRAGMA table_info(promotion_campaigns)')]
        new_campaign = dict(zip(campaign_columns, migrated['promotion_campaigns'][0]))
        new_campaign.update(id='new-campaign', code='NEW')
        if 'eligibility_group' in new_campaign:
            new_campaign['eligibility_group'] = 'independent'
        conn.execute(
            f"INSERT INTO promotion_campaigns ({','.join(campaign_columns)}) "
            f"VALUES ({','.join('?' for _ in campaign_columns)})", list(new_campaign.values()))
        columns = [r[1] for r in conn.execute('PRAGMA table_info(promotion_claims)')]
        values = dict(zip(columns, migrated['promotion_claims'][0]))
        values.update(id='new-claim', campaign_id='new-campaign', eligibility_group='independent')
        sql = f"INSERT INTO promotion_claims ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})"
        conn.execute(sql, list(values.values()))
        values.update(id='duplicate-claim')
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql, list(values.values()))
