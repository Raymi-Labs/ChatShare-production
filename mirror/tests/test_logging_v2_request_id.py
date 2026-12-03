"""Logging v2 step 1: one request number, adopted only from trusted callers."""
import re

import pytest
from mirror.observability import CURRENT, Context, internal_headers, trusted_caller

from mirror import tracecontext as tc
from tests.conftest import as_seat

RID = "0123456789abcdef0123456789abcdef"
PARENT = "1111111111111111"


def test_traceparent_round_trip_and_rejections():
    assert tc.parse_traceparent(f"00-{RID}-{PARENT}-01") == (RID, PARENT, True)
    assert tc.parse_traceparent(f"00-{RID}-{PARENT}-00")[2] is False
    for bad in ("", "garbage", f"01-{RID}-{PARENT}-01", f"00-{'0'*32}-{PARENT}-01",
                f"00-{RID}-{'0'*16}-01", f"00-{RID[:-1]}-{PARENT}-01"):
        assert tc.parse_traceparent(bad) is None


def test_inbound_prefers_traceparent_then_request_id_only_when_trusted():
    both = {"traceparent": f"00-{RID}-{PARENT}-01", "x-request-id": "f" * 32}
    chosen = tc.inbound(both, trusted=True)
    assert (chosen.request_id, chosen.parent_span, chosen.trusted) == (RID, PARENT, True)
    assert tc.inbound({"x-request-id": RID.upper()}, trusted=True).request_id == RID
    fresh = tc.inbound(both, trusted=False)
    assert fresh.request_id not in (RID, "f" * 32) and fresh.parent_span == "" and not fresh.trusted
    assert tc.REQUEST_ID.fullmatch(fresh.request_id)


def test_outbound_headers_carry_one_number_three_ways():
    h = tc.outbound_headers(RID, PARENT)
    assert h == {"x-request-id": RID, "traceparent": f"00-{RID}-{PARENT}-01", "x-cs-trace": RID[:16]}


def test_strip_removes_all_identifiers_before_third_parties():
    sent = {"X-Request-ID": RID, "Traceparent": "x", "tracestate": "y", "X-CS-Trace": "z",
            "x-cs-hop": "2", "Accept": "text/event-stream"}
    assert tc.strip(sent) == {"Accept": "text/event-stream"}


def test_trusted_caller_requires_edge_flag_or_exact_internal_key():
    assert trusted_caller({"x-cs-edge-trusted": "1"}, "")
    assert trusted_caller({"x-mirror-internal-key": "k" * 40}, "k" * 40)
    assert not trusted_caller({"x-mirror-internal-key": "wrong"}, "k" * 40)
    assert not trusted_caller({"x-mirror-internal-key": ""}, "")
    assert not trusted_caller({"x-cs-edge-trusted": "true"}, "")


def test_internal_headers_reuse_current_request_number():
    token = CURRENT.set(Context(trace=RID[:16], request=RID))
    try:
        h = internal_headers("key")
    finally:
        CURRENT.reset(token)
    assert h["x-request-id"] == RID and h["traceparent"].startswith(f"00-{RID}-")
    assert h["x-mirror-internal-key"] == "key"


def test_internal_headers_without_request_get_a_fresh_valid_number():
    h = internal_headers("key")
    assert re.fullmatch(r"[0-9a-f]{32}", h["x-request-id"])
    assert h["x-cs-trace"] == h["x-request-id"][:16]


async def test_untrusted_browser_cannot_choose_its_request_number(proxy):
    client, base, _, upstream = proxy
    response = await client.post(
        base + "/backend-api/f/conversation",
        json={"messages": [], "parent_message_id": "root"},
        headers={**as_seat("seat-1"), "x-request-id": RID, "traceparent": f"00-{RID}-{PARENT}-01"},
    )
    given = response.headers["x-request-id"]
    assert given != RID and re.fullmatch(r"[0-9a-f]{32}", given)
    assert response.headers["x-cs-trace"] == given[:16]
    leaked = {k.lower() for k in upstream.seen[-1].headers} & set(tc.INTERNAL_HEADERS)
    assert not leaked


async def test_edge_trusted_request_number_is_kept_end_to_end(proxy):
    client, base, _, upstream = proxy
    response = await client.post(
        base + "/backend-api/f/conversation",
        json={"messages": [], "parent_message_id": "root"},
        headers={**as_seat("seat-1"), "x-cs-edge-trusted": "1", "traceparent": f"00-{RID}-{PARENT}-01"},
    )
    assert response.headers["x-request-id"] == RID
    assert response.headers["x-cs-trace"] == RID[:16]
    leaked = {k.lower() for k in upstream.seen[-1].headers} & set(tc.INTERNAL_HEADERS)
    assert not leaked


# --- Logging v2 step 2: fields on every mirror log row -----------------------

def test_account_payload_slot_id_reaches_settings():
    import os

    from mirror.accounts import Account, settings_for
    from mirror.config import load_settings
    acc = Account.from_json({"account_id": "acc-9", "slot_id": "vm-pro-01", "plan": "plus"})
    assert acc.slot_id == "vm-pro-01"
    assert Account.from_json({"account_id": "acc-9"}).slot_id == ""
    os.environ.setdefault("MIRROR_ACCESS_TOKEN", "")
    try:
        template = load_settings()
    except Exception:
        pytest.skip("settings need environment")
    assert settings_for(template, acc).slot_id == "vm-pro-01"


def test_emit_row_has_v2_fields_and_no_ip():
    from mirror.observability import emit

    class Sink:
        rows = []

        def add(self, row, span=False):  # same signature as Reporter.add
            if not span:
                self.rows.append(row)

    sink = Sink()
    token = CURRENT.set(Context(trace=RID[:16], request=RID, sink=sink, account="acc-1", seat="seat-2"))
    CURRENT.get().slot_id = "vm-plus-3"
    CURRENT.get().upstream_status = 429
    try:
        emit("send", "send.fail", ok=False, status=502, ms=1234, error="rate_limit")
    finally:
        CURRENT.reset(token)
    row = sink.rows[-1]
    assert row["request_id"] == RID and row["trace_id"] == RID[:16]
    assert (row["account_id"], row["seat"], row["slot_id"]) == ("acc-1", "seat-2", "vm-plus-3")
    assert (row["status"], row["upstream_status"], row["duration_ms"]) == (502, 429, 1234)
    assert "ip" not in row and "email" not in row
