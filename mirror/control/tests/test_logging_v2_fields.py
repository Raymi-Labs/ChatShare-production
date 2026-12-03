"""Logging v2 step 2 (control): no IP; grant calls echo account/seat/slot ids."""
from mirror_control.logging import Event


class Capture:
    def __init__(self):
        self.rows = []

    def submit(self, row):
        self.rows.append(row)


async def test_ingress_rows_never_carry_peer_ip():
    import httpx
    from fastapi import FastAPI
    from mirror_control.observability import TraceMiddleware

    capture = Capture()
    app = FastAPI()
    app.add_middleware(TraceMiddleware, writer=capture, key="k")

    @app.get("/x")
    async def x():
        return {"ok": True}

    transport = httpx.ASGITransport(app=app, client=("203.0.113.7", 1234))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        await c.get("/x")
    events = [r for r in capture.rows if isinstance(r, Event)]
    assert events and all(r.ip == "" for r in events)
    assert "203.0.113.7" not in repr(capture.rows)


def test_grant_responses_echo_serving_ids(db, at):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from mirror_control import clock
    from mirror_control.access_web import install

    from tests import test_compensation as tc

    with clock.frozen(at):
        g = tc.grant(db, at)  # creates acc-1 and an active commercial grant
        db.write_now(lambda c: c.execute("UPDATE accounts SET slot_id='vm-plus-9' WHERE account_id='acc-1'"))
        app = FastAPI()
        install(app, db, "https://control.test", "https://mirror.test",
                {"c": dict(secret="x" * 32, tiers=["plus"], max_ttl=2592000)})
        with TestClient(app) as client:
            r = client.get("/v1/grants/" + g["grant_id"] + "/health",
                           headers={"x-mirror-client": "c", "authorization": "Bearer " + "x" * 32})
    assert r.status_code == 200
    assert r.headers["x-cs-account-id"] == "acc-1"
    assert r.headers["x-cs-seat"].startswith("pb-")
    assert r.headers["x-cs-slot-id"] == "vm-plus-9"
