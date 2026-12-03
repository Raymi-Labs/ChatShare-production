"""Phase-4 pool admin: settings, status view, proxy management."""
from __future__ import annotations

import pytest
from carpool import pool_admin, clock
from carpool.db import Db


@pytest.fixture
def at() -> int:
    return 1767225600


# ---------------------------------------------------------------- settings


def test_settings_get_returns_seeded_defaults(db: Db):
    result = db.read_now(lambda c: pool_admin.get_settings_on(c))
    assert result["cooling_ttl_seconds"] == "600"
    assert result["max_active_processes"] == "6"
    assert result["warming_timeout_seconds"] == "60"


def test_settings_put_roundtrip(db: Db, at: int):
    db.write_now(lambda c: pool_admin.set_setting_on(c, "cooling_ttl_seconds", "300", at))
    result = db.read_now(lambda c: pool_admin.get_settings_on(c))
    assert result["cooling_ttl_seconds"] == "300"


def test_settings_put_max_active_processes(db: Db, at: int):
    db.write_now(lambda c: pool_admin.set_setting_on(c, "max_active_processes", "12", at))
    result = db.read_now(lambda c: pool_admin.get_settings_on(c))
    assert result["max_active_processes"] == "12"


def test_settings_put_rejects_below_minimum(db: Db, at: int):
    with pytest.raises(ValueError, match="value_out_of_range"):
        db.write_now(lambda c: pool_admin.set_setting_on(c, "cooling_ttl_seconds", "10", at))


def test_settings_put_rejects_above_maximum(db: Db, at: int):
    with pytest.raises(ValueError, match="value_out_of_range"):
        db.write_now(lambda c: pool_admin.set_setting_on(c, "max_active_processes", "999", at))


def test_settings_put_rejects_non_integer(db: Db, at: int):
    with pytest.raises(ValueError, match="value_not_integer"):
        db.write_now(lambda c: pool_admin.set_setting_on(c, "cooling_ttl_seconds", "fast", at))


def test_settings_put_rejects_unknown_key(db: Db, at: int):
    with pytest.raises(ValueError, match="unknown_key"):
        db.write_now(lambda c: pool_admin.set_setting_on(c, "warming_timeout_seconds", "30", at))


# ---------------------------------------------------------------- proxy management


def test_add_proxy_appears_in_list_as_available(db: Db, at: int):
    db.write_now(lambda c: pool_admin.add_proxy_on(c, "socks5h://u:p@1.2.3.4:1080", "1.2.3.4", at))
    rows = db.read_now(lambda c: pool_admin.list_proxies_on(c))
    assert len(rows) == 1
    assert rows[0]["state"] == "available"
    assert rows[0]["exit_ip"] == "1.2.3.4"


def test_add_proxy_rejects_empty_url(db: Db, at: int):
    with pytest.raises(ValueError, match="url_required"):
        db.write_now(lambda c: pool_admin.add_proxy_on(c, "   ", "", at))


def test_add_multiple_proxies_all_listed(db: Db, at: int):
    db.write_now(lambda c: pool_admin.add_proxy_on(c, "socks5h://u:p@1.1.1.1:1080", "1.1.1.1", at))
    db.write_now(lambda c: pool_admin.add_proxy_on(c, "socks5h://u:p@2.2.2.2:1080", "2.2.2.2", at))
    rows = db.read_now(lambda c: pool_admin.list_proxies_on(c))
    assert len(rows) == 2


def test_mark_dead_changes_state(db: Db, at: int):
    row = db.write_now(lambda c: pool_admin.add_proxy_on(c, "socks5h://u:p@3.3.3.3:1080", "3.3.3.3", at))
    proxy_id = row["proxy_id"]
    db.write_now(lambda c: pool_admin.mark_dead_on(c, proxy_id, at))
    rows = db.read_now(lambda c: pool_admin.list_proxies_on(c))
    assert rows[0]["state"] == "dead"


def test_mark_dead_unbinds_account(db: Db, at: int):
    from tests.conftest import add_public_account as add_account
    add_account(db, "acc-ph4", at=at)
    row = db.write_now(lambda c: pool_admin.add_proxy_on(c, "socks5h://u:p@4.4.4.4:1080", "4.4.4.4", at))
    proxy_id = row["proxy_id"]
    db.write_now(lambda c: c.execute(
        "UPDATE accounts SET proxy_pool_id=? WHERE account_id=?", (proxy_id, "acc-ph4")
    ))
    db.write_now(lambda c: pool_admin.mark_dead_on(c, proxy_id, at))
    bound = db.read_now(lambda c: c.execute(
        "SELECT proxy_pool_id FROM accounts WHERE account_id=?", ("acc-ph4",)
    ).fetchone()["proxy_pool_id"])
    assert bound is None


def test_mark_dead_unknown_proxy_raises(db: Db, at: int):
    with pytest.raises(ValueError, match="proxy_not_found"):
        db.write_now(lambda c: pool_admin.mark_dead_on(c, "px_nonexistent", at))


# ---------------------------------------------------------------- pool status


def test_pool_status_returns_process_totals(db: Db, at: int):
    from tests.conftest import add_public_account as add_account
    add_account(db, "acc-s1", at=at)
    db.write_now(lambda c: c.execute(
        "UPDATE accounts SET proc_state='warming' WHERE account_id='acc-s1'"
    ))
    result = db.read_now(lambda c: pool_admin.pool_status_on(c))
    assert result["process_totals"]["warming"] == 1


def test_pool_status_proxy_totals(db: Db, at: int):
    db.write_now(lambda c: pool_admin.add_proxy_on(c, "socks5h://u:p@5.5.5.5:1080", "5.5.5.5", at))
    db.write_now(lambda c: pool_admin.add_proxy_on(c, "socks5h://u:p@6.6.6.6:1080", "6.6.6.6", at))
    result = db.read_now(lambda c: pool_admin.pool_status_on(c))
    assert result["proxy_totals"]["available"] == 2


def test_pool_status_account_includes_bound_proxy(db: Db, at: int):
    from tests.conftest import add_public_account as add_account
    add_account(db, "acc-s2", at=at)
    row = db.write_now(lambda c: pool_admin.add_proxy_on(c, "socks5h://u:p@7.7.7.7:1080", "7.7.7.7", at))
    proxy_id = row["proxy_id"]
    db.write_now(lambda c: c.execute(
        "UPDATE accounts SET proxy_pool_id=? WHERE account_id=?", (proxy_id, "acc-s2")
    ))
    result = db.read_now(lambda c: pool_admin.pool_status_on(c))
    acc = next(a for a in result["accounts"] if a["account_id"] == "acc-s2")
    assert acc["bound_proxy"] is not None
    assert acc["bound_proxy"]["exit_ip"] == "7.7.7.7"
