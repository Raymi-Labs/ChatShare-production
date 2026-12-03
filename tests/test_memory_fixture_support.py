"""Explicit preparation for legacy tests whose account setup means sellable supply.

No autouse fixture and no gate monkeypatch: callers name the account and clock.
Memory-policy acceptance tests deliberately keep their unknown-account setup.
"""
import json
import time

from utils import store


def prepared_memory_off(token, *, now=None, conn=None):
    stamp = int(time.time()) if now is None else int(now)
    policy = {"status": "ok", "reason": "ok",
              "settings": {"sunshine": False, "moonshine": False}}
    if conn is None:
        assert store.set_memory_policy(token, policy, stamp)
        return
    # Some fixtures are already inside a transaction on their isolated DB.
    # Use that same connection instead of opening a competing writer.
    payload = {"checked_at": stamp, "dimensions": {
        "memory_policy": {**policy, "checked_at": stamp}}}
    conn.execute(
        "INSERT INTO account_probe_dimensions(token,payload,checked_at) VALUES (?,?,?) "
        "ON CONFLICT(token) DO UPDATE SET payload=excluded.payload,checked_at=excluded.checked_at",
        (token, json.dumps(payload), stamp))


def benefits_account(token, *, now=None):
    """Explicitly designate synthetic supply for trial/promotion tests."""
    from utils import promotion_pool
    row = store.get_account(token)
    assert row, 'benefits fixture needs an existing synthetic account'
    promotion_pool.set_purpose(row['account_id'], 'benefits', now=now)
