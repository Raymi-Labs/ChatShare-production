"""Paid capacity and exclusivity count an *account*, not a credential row.

One ``accounts`` row is a credential; one account can hold several. A rotated
``sess-`` cookie leaves its old key behind, a history import wrote a row per token
file line, and ``plan_type=unknown`` leftovers accumulate -- measured on production
2026-09-14, one account carried 9 duplicate pro session rows plus 2 unknown
leftovers. The selection path learned this (``store.dedupe_*``): an account is one
candidate however many rows describe it.

The admission decision did not. ``seed_lifecycle._candidate_denial`` counted the
*peers* of a candidate account by the single token each peer was bound to, so a peer
bound through a **sibling row of the same account** was invisible:

  - a shared account with N rows admitted up to N x ``max_shared_seeds_per_account``
    Seeds, and
  - a solo account accepted a second "exclusive" user through a sibling row.

The second one is customer-visible: a user buys exclusivity and shares the upstream
account anyway. Capacity is a property of the account -- a real resource -- not of a
credential description, and the defect scales with the number of duplicate rows.

What this file pins: the peer set spans the candidate's sibling rows, *and* that it
does not over-merge. The criterion for "these rows are one account" is
``store.account_identity_key``: ``real_email`` where the row decodes one, the row's
own token otherwise. Rows with no decoded identity are never merged into another
account -- nothing ties them together, and merging would deny a legitimate candidate.
Over-serving is not cured by under-serving.

The two *calibers* stay deliberately distinct: shared compares the number of
Seeds that still hold a live entitlement against the capacity, solo only asks
whether the account is already exclusively held. Widening the peer set must not
flatten that difference. (Both count *occupancy*, not binding rows -- see
``tests/test_seat_release_and_denial_metrics.py`` for the release timing itself.)
"""
import itertools
import time

import pytest
from test_memory_fixture_support import prepared_memory_off

from chatgpt import authorization as auth
from utils import configs, globals, store

# 每个用例一组唯一 token：号池结构在用例之间共享，固定值会互相污染。
_seq = itertools.count()


def _tok(prefix="sess"):
    return f"{prefix}-{next(_seq)}"


@pytest.fixture(autouse=True)
def isolated(db, monkeypatch):
    monkeypatch.setattr(globals, 'seed_map', {})
    monkeypatch.setattr(globals, 'error_token_list', [])
    monkeypatch.setattr(globals, 'antiban_dead_tokens', {})
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 1, raising=False)


def account(token, tier='pro', email=None):
    store.upsert_account(token, plan_type=tier, real_email=email, status='healthy')
    prepared_memory_off(token)


def user(seed, account_token='', tier='pro', density='shared', status='frozen'):
    email = f'{seed}@example.test'
    store.create_user_with_trial(email, password_hash='synthetic', seed=seed,
                                 status='active', trial_tier='plus', trial_total=3)
    store.upsert_user(seed, current_account=account_token, plan_type=tier, status=status)
    store.create_order(f'order-{seed}', email, f'{tier}-{density}-1m', '1', status='pending')
    store.activate_order(f'order-{seed}', int(time.time()) + 86400)
    globals.seed_map[seed] = dict(token=account_token, plan_type=tier, status=status, conversations=[])


def _siblings(token):
    with store._connect() as conn:
        return store.sibling_account_tokens(conn, token)


# ------------------------------------------------------------------ the criterion

def test_sibling_tokens_are_the_rows_of_one_account(db):
    """解出同一身份的每一行都属于这个账号，包括 ``plan_type=unknown`` 的残留行。"""
    email = 'sib@example.test'
    live, stale, leftover = _tok('sess-live'), _tok('sess-stale'), _tok('sess-leftover')
    account(live, tier='pro', email=email)
    account(stale, tier='pro', email=email)
    account(leftover, tier='unknown', email=email)

    assert sorted(_siblings(live)) == sorted([live, stale, leftover])
    assert sorted(_siblings(leftover)) == sorted([live, stale, leftover])


def test_sibling_tokens_normalise_identity_like_account_identity_key(db):
    """SQL 判据与 ``account_identity_key`` 必须对同一批行给出同一个分组。

    两条路径各写了一份身份判据（选号用 Python、准入用 SQL），分开演化就会出现
    「选号认为是一个账号、准入认为是两个」。这里用一份带大小写与空白的身份同时
    钉住两者。
    """
    messy, clean = _tok('sess-messy'), _tok('sess-clean')
    account(messy, tier='pro', email='  Owner@Example.test \t')
    account(clean, tier='pro', email='owner@example.test')

    rows = [{"token": messy, "real_email": '  Owner@Example.test \t'},
            {"token": clean, "real_email": 'owner@example.test'}]
    assert len(store.dedupe_accounts(rows)) == 1
    assert sorted(_siblings(messy)) == sorted([messy, clean])


def test_sibling_tokens_never_merge_rows_without_identity(db):
    """解不出身份的行只代表自己：把它并进别人就是把一个真实候选排除出号池。"""
    a, b = _tok('sess-noid'), _tok('sess-noid')
    account(a, tier='pro', email=None)
    account(b, tier='pro', email='')

    assert _siblings(a) == [a]
    assert _siblings(b) == [b]


# ------------------------------------------------------------------ shared quota

def test_shared_capacity_counts_an_account_not_its_rows():
    """一个账号有第二行，共享档不能因此多放进一个 seed。"""
    email = 'shared-dupe@example.test'
    first, second = _tok('sess-shared'), _tok('sess-shared')
    account(first, email=email)
    account(second, email=email)
    user('peer', first, status='active')
    user('newcomer')

    assert auth._resolve_seed_account('newcomer') == ''
    assert store.get_user('newcomer')['current_account'] == ''
    assert store.get_user('newcomer')['status'] == 'frozen'
    assert globals.seed_map['newcomer']['token'] == ''


def test_shared_capacity_spends_the_quota_of_a_duplicated_account_before_opening_another():
    """容量用完的那个账号不能靠另一行续命，但**别的账号**照常可选。"""
    duplicated = 'shared-full@example.test'
    first, second = _tok('aaa-dup'), _tok('aaa-dup')
    account(first, email=duplicated)
    account(second, email=duplicated)
    elsewhere = _tok('zzz-spare')
    account(elsewhere, email='shared-spare@example.test')
    user('peer', first, status='active')
    user('newcomer')

    assert auth._resolve_seed_account('newcomer') == elsewhere
    assert store.get_user('newcomer')['current_account'] == elsewhere


def test_shared_quota_is_not_collapsed_for_a_duplicated_account(monkeypatch):
    """按身份计数不等于每个账号只放一个：容量 2 时同一账号仍收得下第二个 seed。"""
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 2)
    email = 'shared-two@example.test'
    first, second = _tok('sess-two'), _tok('sess-two')
    account(first, email=email)
    account(second, email=email)
    user('peer', first, status='active')
    user('newcomer')

    assert auth._resolve_seed_account('newcomer') == first
    assert store.get_user('newcomer')['current_account'] == first


def test_an_undecoded_row_is_not_absorbed_by_a_full_account():
    """没有身份证据的残留行仍是一个独立候选，不会替满载账号代收。"""
    account('sess-known-full', email='full@example.test')
    ghost = _tok('sess-ghost')
    account(ghost, email=None)
    user('peer', 'sess-known-full', status='active')
    user('newcomer')

    assert auth._resolve_seed_account('newcomer') == ghost


# --------------------------------------------------------------- exclusive slots

def test_solo_exclusivity_counts_an_account_not_its_rows():
    """同一个账号的两行，放不进第二个「独占」用户。"""
    email = 'solo-dupe@example.test'
    first, second = _tok('sess-solo'), _tok('sess-solo')
    account(first, email=email)
    account(second, email=email)
    user('exclusive', first, density='solo', status='active')
    user('newcomer', density='solo')

    assert auth._resolve_seed_account('newcomer') == ''
    assert store.get_user('newcomer')['current_account'] == ''
    assert store.get_user('newcomer')['status'] == 'frozen'


def test_solo_without_a_healthy_duplicate_row_is_still_denied():
    """独享账号的另一行**不健康**时也不能用：独占看的是账号，不是那一行状态。"""
    email = 'solo-half@example.test'
    well, sick = _tok('sess-solo-well'), _tok('sess-solo-sick')
    account(well, email=email)
    store.upsert_account(sick, plan_type='pro', real_email=email, status='unhealthy')
    user('exclusive', well, density='solo', status='active')
    user('newcomer', density='solo')

    assert auth._resolve_seed_account('newcomer') == ''


def test_a_second_exclusive_user_still_gets_another_account():
    """去重不误伤：并不同属一个账号的独享候选照常分配。"""
    first = _tok('sess-solo-one')
    second = _tok('sess-solo-two')
    account(first, email='solo-one@example.test')
    account(second, email='solo-two@example.test')
    user('exclusive', first, density='solo', status='active')
    user('newcomer', density='solo')

    assert auth._resolve_seed_account('newcomer') == second
    assert store.get_user('newcomer')['current_account'] == second


def test_solo_conflict_outranks_capacity_when_the_peer_is_shared():
    """共享用户占着的账号同样不是可独享的：一行独享都不该落在它上面。"""
    email = 'solo-vs-shared@example.test'
    first, second = _tok('sess-mix'), _tok('sess-mix')
    account(first, email=email)
    account(second, email=email)
    user('peer', first, density='shared', status='active')
    user('newcomer', density='solo')

    assert auth._resolve_seed_account('newcomer') == ''
