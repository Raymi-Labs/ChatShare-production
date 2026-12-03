"""Logging v2 step 2 (public site): no IP in telemetry; slot_id served to mirror."""
import httpx
from carpool.logging import Event


class Capture:
    def __init__(self):
        self.rows = []

    def submit(self, row):
        self.rows.append(row)


async def test_ingress_rows_never_carry_peer_ip():
    from carpool.observability import TraceMiddleware
    from fastapi import FastAPI

    capture = Capture()
    app = FastAPI()
    app.add_middleware(TraceMiddleware, writer=capture, key="k")

    @app.get("/x")
    async def x():
        return {"ok": True}

    transport = httpx.ASGITransport(app=app, client=("198.51.100.9", 4321))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        await c.get("/x")
    events = [r for r in capture.rows if isinstance(r, Event)]
    assert events and all(r.ip == "" for r in events)
    assert "198.51.100.9" not in repr(capture.rows)


def test_account_payload_includes_slot_id(db, at):
    from carpool import accounts
    from tests.conftest import add_account

    add_account(db, "acc-1")
    db.write_now(lambda c: c.execute("UPDATE accounts SET slot_id='vm-free-2' WHERE account_id='acc-1'"))
    payload = db.read_now(lambda c: accounts.credentials_for_on(c, "acc-1"))
    assert payload is not None, "synthetic account must be serviceable"
    assert payload["slot_id"] == "vm-free-2"
