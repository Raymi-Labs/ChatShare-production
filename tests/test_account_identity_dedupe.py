"""Selection counts an *account* once, however many rows describe it.

An ``accounts`` row is a **credential**, not an account. A rotated ``sess-`` cookie
and a history import both leave extra rows behind for one account (measured on
production 2026-09-14: 9 duplicate pro session rows plus 2 ``plan_type=unknown``
leftovers for a single account). Selection used to weigh those rows one by one, so
that account took roughly nine times its share of traffic. Over-allocation is not
merely waste: one upstream account absorbing far more request density than expected
is exactly the pattern that gets an account rate-limited or banned, i.e. the hazard
the antiban layer exists to avoid.

The identity criterion is ``real_email``: the profile email decoded from the
account's own access token (``gateway.identity.decode_account_identity``). Every row
describing one account carries the same value, and reading it never requires
resolving a credential on the selection path. Rows with no decoded identity are
**not** merged -- nothing ties them to another row, and merging them would drop a
real candidate. Under-serving is not the cure for over-serving.

Three things are pinned here: the criterion, dedupe on every selection path (tier
pool, no-tier fallback, AUTO_SEED rotation), and that dedupe never excludes an
account.
"""
import collections
import itertools
import json
import random

import pytest
from test_memory_fixture_support import prepared_memory_off

import utils.configs as configs
import utils.globals as globals
import utils.store as store
from chatgpt import authorization as auth

# 每个用例一组唯一 token：号池结构在用例之间共享，固定值会互相污染。
_seq = itertools.count()


def _tok(prefix="sess"):
    return f"{prefix}-{next(_seq)}"


@pytest.fixture(autouse=True)
def _reset_globals(db):
    globals.token_list.clear()
    globals.error_token_list.clear()
    globals.seed_map.clear()
    globals.refresh_map.clear()
    globals.fp_map.clear()
    globals.antiban_dead_tokens.clear()
    globals._plan_synced.clear()
    yield
    globals.token_list.clear()
    globals.error_token_list.clear()
    globals.seed_map.clear()
    globals.refresh_map.clear()
    globals.fp_map.clear()
    globals.antiban_dead_tokens.clear()
    globals._plan_synced.clear()


# ------------------------------------------------------------------ the criterion

def test_identity_key_is_the_decoded_email_not_the_credential():
    a = {"token": "sess-a", "real_email": "Owner@Example.test"}
    b = {"token": "sess-b", "real_email": " owner@example.test "}
    assert store.account_identity_key(a) == store.account_identity_key(b)
    # 解不出身份时退回到 token 自身：它至少是一个独立候选，不会被并进别人的组。
    assert store.account_identity_key({"token": "x", "real_email": None}) == "token:x"
    assert store.account_identity_key({"token": "x", "real_email": ""}) == "token:x"


def test_dedupe_accounts_collapses_the_rows_of_one_account():
    rows = [
        {"token": "sess-1", "real_email": "a@x.test", "plan_type": "pro", "status": "healthy", "updated_at": 1},
        {"token": "sess-2", "real_email": "a@x.test", "plan_type": "pro", "status": "healthy", "updated_at": 2},
        {"token": "sess-3", "real_email": "b@x.test", "plan_type": "plus", "status": "healthy", "updated_at": 3},
    ]
    assert [r["token"] for r in store.dedupe_accounts(rows)] == ["sess-2", "sess-3"]


def test_dedupe_accounts_keeps_unidentified_rows_apart():
    """没有身份证据的行不能合并：合并就是把它整个排除出号池。"""
    rows = [
        {"token": "ghost-1", "real_email": None, "plan_type": "unknown", "status": "healthy"},
        {"token": "ghost-2", "real_email": "", "plan_type": "unknown", "status": "healthy"},
    ]
    assert [r["token"] for r in store.dedupe_accounts(rows)] == ["ghost-1", "ghost-2"]


def test_dedupe_accounts_keeps_the_row_the_pool_has_been_using():
    """代表行必须是活的那一行：健康的、档位已知的、带刷新缓存的。"""
    stale = {"token": "sess-stale", "real_email": "a@x.test", "plan_type": "unknown",
             "status": "unhealthy", "updated_at": 99}
    known = {"token": "sess-known", "real_email": "a@x.test", "plan_type": "pro",
             "status": "healthy", "updated_at": 1}
    cached = dict(known, token="sess-cached", refresh_info='{"token": "at"}')
    assert [r["token"] for r in store.dedupe_accounts([stale, known, cached])] == ["sess-cached"]
    # 档位已知 > 档位未知：unknown 残留行不能顶掉带档位的活行。
    assert [r["token"] for r in store.dedupe_accounts([stale, known])] == ["sess-known"]


# ------------------------------------------------------------- store candidate queries

def test_healthy_accounts_count_an_account_once(db):
    email = "dup@example.test"
    rows = [_tok("sess-dup") for _ in range(9)]
    for t in rows:
        store.upsert_account(t, plan_type="pro", real_email=email, status="healthy")
    other = _tok("plus-other")
    store.upsert_account(other, plan_type="plus", real_email="other@example.test", status="healthy")

    healthy = store.get_healthy_accounts()
    assert len(healthy) == 2
    assert other in [r["token"] for r in healthy]
    assert len([r for r in healthy if r["real_email"] == email]) == 1


def test_tier_pool_counts_an_account_once(db):
    email = "dup-tier@example.test"
    rows = [_tok("sess-tier") for _ in range(9)]
    for t in rows:
        store.upsert_account(t, plan_type="pro", real_email=email, status="healthy")

    pool = store.get_account_by_plan("pro")
    assert len(pool) == 1, [r["token"] for r in pool]
    assert pool[0]["plan_type"] == "pro"


def test_unknown_leftovers_of_a_known_account_collapse_into_it(db):
    """生产形态的另一半：``plan_type=unknown`` 残留行是**同一账号**的行。"""
    email = "mixed@example.test"
    live = _tok("sess-live")
    store.upsert_account(live, plan_type="pro", real_email=email, status="healthy")
    store.annotate_account(live, refresh_info=json.dumps({"token": "at"}))
    leftover = _tok("sess-leftover")
    store.upsert_account(leftover, plan_type="unknown", real_email=email, status="healthy")

    assert [r["token"] for r in store.get_account_by_plan("pro")] == [live]
    assert [r["token"] for r in store.get_healthy_accounts()] == [live]


def test_unidentified_leftovers_are_still_selectable(db):
    """去重不等于排除：解不出身份的 unknown 行仍是一个候选。"""
    a, b = _tok("sess-noid"), _tok("sess-noid")
    store.upsert_account(a, plan_type="unknown", real_email=None, status="healthy")
    store.upsert_account(b, plan_type="unknown", real_email=None, status="healthy")

    assert [r["token"] for r in store.get_healthy_accounts()] == [a, b]
    assert set(store.load_all()["token_list"]) == {a, b}


# ------------------------------------------------------------------ selection paths

def test_tier_pool_shares_traffic_per_account_not_per_row(db):
    """9 行同一账号 + 1 行另一账号：概率必须是 50/50，不是 90/10。"""
    dup_email = "dup-share@example.test"
    dup_tokens = [_tok("sess-share") for _ in range(9)]
    for t in dup_tokens:
        store.upsert_account(t, plan_type="pro", real_email=dup_email, status="healthy")
        prepared_memory_off(t)
    other = _tok("pro-other")
    store.upsert_account(other, plan_type="pro", real_email="other@example.test", status="healthy")
    prepared_memory_off(other)

    random.seed(20260914)
    picks = collections.Counter(auth._pick_healthy_account("pro") for _ in range(2000))
    assert sum(picks.values()) == 2000
    dup_share = sum(n for t, n in picks.items() if t in dup_tokens)
    assert 0.42 < dup_share / 2000 < 0.58, picks
    assert picks[other] > 0


def test_no_tier_fallback_shares_traffic_per_account_not_per_row(db):
    """无档位回退（运营者 seed / 直传 token 老链路）走的是同一个判据。"""
    dup_email = "dup-fallback@example.test"
    dup_tokens = [_tok("sess-fb") for _ in range(9)]
    for t in dup_tokens:
        store.upsert_account(t, plan_type="pro", real_email=dup_email, status="healthy")
        prepared_memory_off(t)
    other = _tok("pro-fb-other")
    store.upsert_account(other, plan_type="pro", real_email="fb-other@example.test", status="healthy")
    prepared_memory_off(other)

    random.seed(20260915)
    picks = collections.Counter(auth._pick_healthy_account() for _ in range(2000))
    dup_share = sum(n for t, n in picks.items() if t in dup_tokens)
    assert 0.42 < dup_share / 2000 < 0.58, picks
    assert picks[other] > 0


def test_multi_group_scope_counts_an_account_once(db):
    """跨号组取行（``plan_types``）时，同一账号的重复只有合并后才看得见。

    一个账号的两行可以分属两档（升级后的历史行），而 ``plan_types`` 是按档取行
    再拼起来的 —— 去重必须发生在拼好的名单上，否则那个账号在两个档里各占一份。
    """
    email = "upgraded@example.test"
    old_plus = _tok("sess-up-plus")
    new_pro = _tok("sess-up-pro")
    store.upsert_account(old_plus, plan_type="plus", real_email=email, status="healthy")
    prepared_memory_off(old_plus)
    store.upsert_account(new_pro, plan_type="pro", real_email=email, status="healthy")
    prepared_memory_off(new_pro)
    other = _tok("sess-up-other")
    store.upsert_account(other, plan_type="plus", real_email="up-other@example.test", status="healthy")
    prepared_memory_off(other)

    random.seed(20260918)
    picks = collections.Counter(
        auth._pick_healthy_account(None, ["pro", "plus"]) for _ in range(2000)
    )
    share = sum(n for t, n in picks.items() if t in {old_plus, new_pro})
    assert 0.42 < share / 2000 < 0.58, picks
    assert picks[other] > 0


def test_auto_seed_rotation_counts_an_account_once(db, monkeypatch):
    monkeypatch.setattr(configs, "auto_seed", True)
    monkeypatch.setattr(configs, "authorization_list", ["caller"])
    monkeypatch.setattr(configs, "random_token", True)

    dup_email = "dup-auto@example.test"
    dup_tokens = [_tok("sess-auto") for _ in range(9)]
    for t in dup_tokens:
        store.upsert_account(t, plan_type="pro", real_email=dup_email, status="healthy")
    other = _tok("pro-auto-other")
    store.upsert_account(other, plan_type="pro", real_email="auto-other@example.test", status="healthy")

    loaded = store.load_all()
    globals.token_list[:] = loaded["token_list"]
    globals.error_token_list[:] = loaded["error_token_list"]

    random.seed(20260916)
    picks = collections.Counter(auth.get_req_token("caller") for _ in range(2000))
    assert sum(picks.values()) == 2000
    dup_share = sum(n for t, n in picks.items() if t in dup_tokens)
    assert 0.42 < dup_share / 2000 < 0.58, picks
    assert picks[other] > 0


def test_auto_seed_rotation_dedupes_credentials_appended_at_runtime(db, monkeypatch):
    """``token_list`` 只是缓存：运行期追加的第二份凭据也要按账号去重。

    运营者给一个已经在池里的账号再导入一份会话 cookie 时，``admin`` 只往
    ``token_list`` 里 append。选号不能因此把这个账号算两次 —— 号池的唯一真相源是
    ``accounts`` 行，不是内存列表的长度。
    """
    monkeypatch.setattr(configs, "auto_seed", True)
    monkeypatch.setattr(configs, "authorization_list", ["caller"])
    monkeypatch.setattr(configs, "random_token", True)

    email = "dup-runtime@example.test"
    dup_tokens = [_tok("sess-rt") for _ in range(9)]
    for t in dup_tokens:
        store.upsert_account(t, plan_type="pro", real_email=email, status="healthy")
    other = _tok("pro-rt-other")
    store.upsert_account(other, plan_type="pro", real_email="rt-other@example.test", status="healthy")

    globals.token_list[:] = dup_tokens + [other]

    random.seed(20260917)
    picks = collections.Counter(auth.get_req_token("caller") for _ in range(2000))
    dup_share = sum(n for t, n in picks.items() if t in dup_tokens)
    assert 0.42 < dup_share / 2000 < 0.58, picks
    assert picks[other] > 0


# ------------------------------------------------------------------ loading the pool

def test_load_all_pools_one_credential_per_account(db):
    email = "pool@example.test"
    live = _tok("sess-pool-live")
    store.upsert_account(live, plan_type="pro", real_email=email, status="healthy")
    store.annotate_account(live, refresh_info=json.dumps({"token": "at"}))
    stale = [_tok("sess-pool-stale") for _ in range(3)]
    for t in stale:
        store.upsert_account(t, plan_type="pro", real_email=email, status="healthy")
    leftover = _tok("sess-pool-unknown")
    store.upsert_account(leftover, plan_type="unknown", real_email=email, status="healthy")

    loaded = store.load_all()
    group = set(stale) | {live, leftover}
    assert [t for t in loaded["token_list"] if t in group] == [live]
    assert not group & set(loaded["error_token_list"])


def test_load_all_keeps_an_all_unhealthy_account_out_of_the_pool(db):
    """去重不能把错误信号洗掉：整组都不健康 = 这个账号不参与轮询。"""
    email = "sick@example.test"
    rows = [_tok("sess-sick") for _ in range(3)]
    for t in rows:
        store.upsert_account(t, plan_type="pro", real_email=email, status="unhealthy")

    loaded = store.load_all()
    survivors = [t for t in loaded["token_list"] if t in set(rows)]
    assert len(survivors) == 1
    assert set(survivors) <= set(loaded["error_token_list"])


def test_load_all_keeps_the_error_signal_of_a_duplicate_row(db):
    """一个账号有一行不健康、一行健康：账号照常参与轮询，且只剩一个候选。"""
    email = "half@example.test"
    sick = _tok("sess-half-sick")
    well = _tok("sess-half-well")
    store.upsert_account(sick, plan_type="pro", real_email=email, status="unhealthy")
    store.upsert_account(well, plan_type="pro", real_email=email, status="healthy")

    loaded = store.load_all()
    assert [t for t in loaded["token_list"] if t in {sick, well}] == [well]
    assert sick in loaded["error_token_list"]
    assert well not in loaded["error_token_list"]


# --------------------------------------------------------------- token-list dedupe

def test_dedupe_tokens_is_order_stable_and_keeps_rowless_tokens(db):
    email = "toks@example.test"
    stale = _tok("sess-tok-stale")
    live = _tok("sess-tok-live")
    store.upsert_account(stale, plan_type="pro", real_email=email, status="healthy")
    store.upsert_account(live, plan_type="pro", real_email=email, status="healthy")
    store.annotate_account(live, refresh_info=json.dumps({"token": "at"}))

    # 活行胜出（它带着刷新缓存），且位置取首次出现处；没有行的 token 原样保留。
    assert store.dedupe_tokens(["ghost", stale, live]) == ["ghost", live]
    assert store.dedupe_tokens([stale, stale]) == [stale]
    assert store.dedupe_tokens([]) == []


def test_dedupe_tokens_degrades_to_the_input_when_identity_is_unreadable(db, monkeypatch):
    """读不到身份就退回旧行为：宁可多算一次，也不能把一个真实候选丢了不发。"""
    email = "degrade@example.test"
    a, b = _tok("sess-deg"), _tok("sess-deg")
    store.upsert_account(a, plan_type="pro", real_email=email, status="healthy")
    store.upsert_account(b, plan_type="pro", real_email=email, status="healthy")
    assert store.dedupe_tokens([a, b]) == [a]

    def _boom():
        raise RuntimeError("database is locked")

    monkeypatch.setattr(store, "_connect", _boom)
    assert store.dedupe_tokens([a, b]) == [a, b]
