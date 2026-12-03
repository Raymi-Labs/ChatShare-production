import asyncio

import httpx
import pytest

from carpool import chrome_transport


async def test_slow_drip_has_total_deadline_and_closes_response(monkeypatch):
    class Stream(httpx.AsyncByteStream):
        closed = False
        async def __aiter__(self):
            for value in b'{"ok":true}':
                await asyncio.sleep(.01)
                yield bytes([value])
        async def aclose(self): self.closed = True
    stream = Stream()
    real = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=stream))
    monkeypatch.setattr(chrome_transport, "REQUEST_TIMEOUT", .035)
    monkeypatch.setattr(chrome_transport.httpx, "AsyncClient",
                        lambda **kwargs: real(**kwargs, transport=transport))
    with pytest.raises(ValueError, match="^chrome_service_timeout$"):
        await chrome_transport.request({"base_url": "https://runtime.test", "api_key": "fixture"}, "GET", "/")
    assert stream.closed


@pytest.mark.parametrize("status,reason,expected", [(429, "upstream_http", "rate_limited"),
    (503, "upstream_http", "upstream_error"), (0, "plan_probe_failed", "probe_failed")])
def test_plan_failure_never_queues_credential_recovery(db, at, status, reason, expected):
    from carpool import health, slots
    from tests.conftest import add_account
    add_account(db, "a")
    result = health.classify(dict(page=200, api=200, signed_in=True, identity_verified=False,
                                 plan_status=status, plan_error=reason))
    assert result[0] == expected
    db.write_now(lambda c: c.execute("INSERT INTO account_health(account_id,state) VALUES ('a',?)", (result[0],)))
    assert db.write_now(lambda c: slots.recover_on(c, at)) == []


def test_capture_expiry_is_preserved_until_commit(db, at):
    from carpool import chrome_imports as imports
    from carpool import linux_chrome
    from tests.test_slot_onboarding import bundle, seed_slot, verified
    payload = bundle()
    payload["cookies"][0]["expires"] = 9999999999
    _, jar = linux_chrome.capture_profile(payload, "America/New_York")
    assert jar.expires[payload["cookies"][0]["name"]] == 9999999999
    slot = seed_slot(db, at)
    draft = db.write_now(lambda c: imports.create_on(c, "admin", "session", "", "plus", slot, True, at))
    verified(db, draft, at)
    import json
    def expire(c):
        proof = json.loads(c.execute("SELECT verified_json FROM chrome_imports WHERE id=?", (draft["id"],)).fetchone()[0])
        proof["cookie_expires"] = {"__Secure-next-auth.session-token": at + 1}
        c.execute("UPDATE chrome_imports SET verified_json=? WHERE id=?", (json.dumps(proof), draft["id"]))
    db.write_now(expire)
    with pytest.raises(ValueError, match="session_dead"):
        db.write_now(lambda c: imports.commit_on(c, draft["id"], "admin", "session", True, at + 2))
    assert db.read_now(lambda c: c.execute("SELECT COUNT(*) FROM account_credentials").fetchone()[0]) == 0
