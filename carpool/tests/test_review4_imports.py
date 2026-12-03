"""Import confirmation must publish a jar that the real mirror can load."""

import json

import pytest

from carpool import accounts, serviceability
from carpool import chrome_imports as imports
from tests.test_slot_onboarding import seed_slot, verified

SESSION = "__Secure-next-auth.session-token"


def preview_with_expiry(db, at, expires):
    slot = seed_slot(db, at)
    draft = db.write_now(
        lambda c: imports.create_on(c, "admin", "sid", "", "plus", slot, True, at)
    )
    verified(db, draft, at)

    def amend(conn):
        proof = json.loads(imports.get_on(conn, draft["id"], "admin", "sid", at)["verified_json"])
        proof["jar"].update({"short": "synthetic", "lasting": "synthetic"})
        proof["cookie_expires"] = expires
        conn.execute("UPDATE chrome_imports SET verified_json=? WHERE id=?",
                     (json.dumps(proof), draft["id"]))

    db.write_now(amend)
    return draft["id"]


@pytest.mark.parametrize("aux_ttl", [1, 60], ids=["expired-aux", "live-aux"])
async def test_confirmed_import_loads_real_mirror_gate(db, at, tmp_path, monkeypatch, aux_ttl):
    from mirror.accounts import Account, StaticAccounts
    from mirror.config import Settings
    from mirror.pool import Pool

    monkeypatch.setattr("mirror.cookies.time.time", lambda: at + 2)
    key = preview_with_expiry(db, at, {SESSION: at + 300, "short": at + aux_ttl, "lasting": at + 60})
    aid = db.write_now(lambda c: imports.commit_on(c, key, "admin", "sid", True, at + 2))
    payload = db.read_now(lambda c: accounts.credentials_for_on(c, aid))
    assert payload is not None
    assert any(row["account_id"] == aid for row in db.read_now(serviceability.inventory_on))
    account = Account.from_json(payload)
    pool = Pool(Settings(upstream_origin="https://chatgpt.com", proxy=None, cookies={},
                         user_agent="fixture", originator="", state_dir=str(tmp_path / "mirror")),
                StaticAccounts([account]))
    worker = None
    try:
        worker = pool._build(account)
        jar = worker.gate.jar.snapshot()
        assert SESSION in jar and "lasting" in jar
        assert ("short" in jar) == (aux_ttl > 2)
        assert ("short" in payload["cookie_expires"]) == (aux_ttl > 2)
        assert payload["cookie_expires"][SESSION] == at + 300
        assert payload["cookie_expires"]["lasting"] == at + 60
        assert set(payload["cookie_expires"]) <= set(payload["jar"])
    finally:
        if worker is not None:
            await worker.gate.aclose()
        await pool.aclose()


@pytest.mark.parametrize("invalid", ["expired-session", "orphan-expiry"])
def test_invalid_expiry_never_publishes_account(db, at, invalid):
    expires = {SESSION: at + (1 if invalid == "expired-session" else 60)}
    if invalid == "orphan-expiry":
        expires["absent"] = at + 60
    key = preview_with_expiry(db, at, expires)
    message = "session_dead" if invalid == "expired-session" else "invalid_cookie_expiry"
    with pytest.raises(ValueError, match="^" + message + "$"):
        db.write_now(lambda c: imports.commit_on(c, key, "admin", "sid", True, at + 2))
    assert db.read_now(lambda c: c.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]) == 0
    assert db.read_now(lambda c: c.execute("SELECT COUNT(*) FROM account_credentials").fetchone()[0]) == 0
    assert db.read_now(serviceability.inventory_on) == []
    assert db.read_now(lambda c: accounts.credentials_for_on(c, "account-new")) is None
    assert db.read_now(lambda c: imports.get_on(c, key, "admin", "sid", at + 2))["state"] == "verified"
