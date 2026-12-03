"""Logging v2 step 2 (site): one JSON line per request with fixed fields."""
import io
import json
from types import SimpleNamespace

from chatshare_site import reqlog
from test_business_edges import env, register  # noqa: F401  (fixtures)

RID = "fedcba9876543210fedcba9876543210"


def _lines(capsys):
    out = capsys.readouterr().out
    return [json.loads(l) for l in out.splitlines() if l.startswith('{"_time"')]


def test_route_template_hides_identifiers():
    assert reqlog.route("/orders/3f2c9a1b7d6e5f40") == "/orders/{id}"
    assert reqlog.route("/api/entitlements/AbCdEfGhIjKlMnOpQrStUv/entry") == "/api/entitlements/{id}/entry"
    assert reqlog.route("/plans?tier=pro") == "/plans"


def test_request_line_has_required_fields_and_no_ip(env, capsys):  # noqa: F811
    c, m, _ = env
    register(c, m)
    capsys.readouterr()
    c.get("/app", headers={"x-cs-edge-trusted": "1", "x-request-id": RID})
    rows = [r for r in _lines(capsys) if r["route"] == "/app"]
    assert rows, "no request line for /app"
    row = rows[-1]
    for key in ("request_id", "status", "upstream_status", "duration_ms", "account_id", "seat", "slot_id", "email", "user_id"):
        assert key in row
    assert row["request_id"] == RID and row["status"] == 200
    assert row["email"] == "a@example.test" and row["user_id"]
    assert not any(k in row for k in ("ip", "remote_addr", "x_forwarded_for", "client"))
    assert "testclient" not in json.dumps(row)


def test_anonymous_request_has_empty_identity(env, capsys):  # noqa: F811
    c, _, _ = env
    capsys.readouterr()
    c.get("/plans")
    row = [r for r in _lines(capsys) if r["route"] == "/plans"][-1]
    assert row["email"] == "" and row["user_id"] == ""


def test_static_and_health_are_not_logged(env, capsys):  # noqa: F811
    c, _, _ = env
    capsys.readouterr()
    c.get("/healthz")
    assert not _lines(capsys)


def test_upstream_ids_recorded_from_control_headers():
    token = reqlog.begin()
    try:
        reqlog.note_upstream(200, 12, account_id="acc-1", seat="pb-7", slot_id="vm-plus-1")
        reqlog.note_upstream(409, 3)
        buf = io.StringIO()
        req = SimpleNamespace(url=SimpleNamespace(path="/api/orders"), method="POST",
                              state=SimpleNamespace(user=None, request_id=RID))
        reqlog.request(req, 409, 20, stream=buf)
    finally:
        reqlog.end(token)
    row = json.loads(buf.getvalue())
    assert row["upstream_status"] == 409 and row["upstream_ms"] == 15
    assert (row["account_id"], row["seat"], row["slot_id"]) == ("acc-1", "pb-7", "vm-plus-1")
