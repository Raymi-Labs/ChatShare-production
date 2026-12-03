"""Presence and load projections must distinguish absence, uncertainty and zero."""
import json

import pytest

from gateway import admin_pool


@pytest.mark.parametrize("token", ["opaque-private-value", "x" * 45])
def test_opaque_identity_does_not_claim_a_credential_type(token):
    row = {"token": token}
    assert admin_pool._credential_presence(row) == {
        "access_token": None, "session_token": None, "refresh_token": None,
    }
    assert admin_pool._credential_form(token) == "未确认"


@pytest.mark.parametrize("inventory", ["broken-json", "[]", '{"credential_set": []}'])
def test_malformed_inventory_keeps_unconfirmed_types_unknown(inventory):
    assert admin_pool._credential_presence({"token": "sess-primary", "refresh_info": inventory}) == {
        "access_token": None, "session_token": True, "refresh_token": None,
    }


def test_partial_bundle_distinguishes_missing_from_unconfirmed_values():
    projection = admin_pool._credential_presence({
        "token": "sess-primary",
        "refresh_info": json.dumps({"credential_set": {
            "session_token": "sess-private-value", "access_token": ["malformed-private-value"],
        }}),
    })
    assert projection == {"access_token": None, "session_token": True, "refresh_token": False}
    assert "private" not in json.dumps(projection)


def test_persisted_refresh_result_confirms_generated_access_token():
    assert admin_pool._credential_presence({
        "token": "sess-primary", "refresh_info": json.dumps({"token": "fk-cached-access"}),
    }) == {"access_token": True, "session_token": True, "refresh_token": None}


def test_trial_mounts_are_people_and_inflight_is_open_requests(db):
    account = "sess-projection-account"
    db.upsert_account(account, plan_type="plus", status="healthy")
    for seed, status in (("first", "trial"), ("second", "trial"), ("paid", "active"), ("held", "holding")):
        db.create_user_with_trial(f"{seed}@example.test", password_hash="synthetic", seed=seed,
                                  status="active", trial_tier="plus", trial_total=3)
        db.upsert_user(seed, current_account=account, plan_type="plus", status=status)
    assert db.reserve_trial("one", "first@example.test", "first", 1)
    assert db.reserve_trial("two", "first@example.test", "first", 1)
    assert db.reserve_trial("returned", "second@example.test", "second", 1)
    assert db.release_trial_reservation("returned", "second")

    before, _ = admin_pool.pool_view(admin_pool.parse_query({}), now=100)
    row = before["rows"][0]
    assert (row["seats_used"], row["trial_bound"], row["trial_inflight"]) == (2, 2, 2)
    assert db.settle_trial_reservation("one", "first")
    after, _ = admin_pool.pool_view(admin_pool.parse_query({}), now=100)
    assert (after["rows"][0]["trial_bound"], after["rows"][0]["trial_inflight"]) == (2, 1)
    assert admin_pool._etag_for(before) != admin_pool._etag_for(after)
    detail = admin_pool.account_detail(row["anon_id"], now=100)
    assert {seat["state"] for seat in detail["seats"]} == {"active", "holding"}


def test_purchasing_during_a_trial_does_not_hide_the_open_request(db):
    account = "sess-upgraded-account"
    db.upsert_account(account, plan_type="plus", status="healthy")
    db.create_user_with_trial("upgrade@example.test", password_hash="synthetic", seed="upgrade-seed",
                              status="active", trial_tier="plus", trial_total=3)
    db.upsert_user("upgrade-seed", current_account=account, plan_type="plus", status="trial")
    assert db.reserve_trial("still-running", "upgrade@example.test", "upgrade-seed", 1)
    assert admin_pool._trial_index()[account] == {"trial_bound": 1, "trial_inflight": 1}

    db.upsert_user("upgrade-seed", status="active")
    assert admin_pool._trial_index()[account] == {"trial_bound": 0, "trial_inflight": 1}
    assert db.release_trial_reservation("still-running", "upgrade-seed")
    assert admin_pool._trial_index()[account] == {"trial_bound": 0, "trial_inflight": 0}


@pytest.mark.parametrize("reader, keys", [
    ("_trial_index", ("trial_bound", "trial_inflight")),
    ("_seat_index", ("seats_used",)),
])
def test_failed_usage_source_is_unavailable_not_zero(db, monkeypatch, reader, keys):
    db.upsert_account("sess-source-failure", plan_type="plus", status="healthy")

    def unavailable():
        raise RuntimeError("synthetic source failure")

    monkeypatch.setattr(admin_pool, reader, unavailable)
    payload, _ = admin_pool.pool_view(admin_pool.parse_query({}), now=100)
    row = payload["rows"][0]
    for key in keys:
        assert row[key] is None
        cell_key = "seats" if key == "seats_used" else key
        assert next(cell["text"] for cell in row["cells"] if cell["key"] == cell_key) == "不可用"
