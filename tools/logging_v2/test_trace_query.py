"""Logging v2 step 4: trace_query parses, filters, redacts and orders lines."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import trace_query as tq  # noqa: E402

RID = "0123456789abcdef0123456789abcdef"
OTHER = "ffffffffffffffffffffffffffffffff"


def test_parse_keeps_only_matching_lines_and_unwraps_docker_json():
    docker_line = json.dumps({"log": json.dumps({"trace": RID[:16], "evt": "client.complete", "request_id": RID,
                                                   "source": "mirror", "status": 200, "ts": 2}) + "\n", "stream": "stdout"})
    lines = "\n".join([
        json.dumps({"_time": "2026-11-02T16:00:00Z", "layer": "edge", "request_id": RID, "status": 200}),
        json.dumps({"_time": "2026-11-02T16:00:01Z", "layer": "edge", "request_id": OTHER, "status": 200}),
        docker_line,
        "not json at all " + RID,
    ])
    rows = tq.parse_lines(lines, RID, "fallback")
    assert [r["layer"] for r in rows] == ["edge", "mirror"]


def test_clean_drops_ip_cookie_and_unknown_fields():
    row = tq.clean({"request_id": RID, "ip": "203.0.113.1", "remote_addr": "x", "cookie": "secret",
                    "authorization": "Bearer x", "email": "a@example.test", "status": 500})
    assert row == {"request_id": RID, "email": "a@example.test", "status": 500}


def test_legacy_16_hex_trace_rows_are_joined():
    row = {"trace_id": RID[:16], "source": "site", "event": "http.response", "at": 5}
    assert tq.matches(row, RID)
    assert not tq.matches({"trace_id": OTHER[:16]}, RID)


def test_main_rejects_malformed_id(capsys):
    assert tq.main(["not-an-id", "--raw"]) == 2


def test_main_reports_missing_layers(monkeypatch, capsys):
    monkeypatch.setattr(tq, "from_raw", lambda *a, **k: [{"layer": "edge", "request_id": RID, "_time": "1"}])
    code = tq.main([RID, "--raw", "--expect", "edge,origin,site"])
    summary = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert code == 1 and summary["missing"] == ["origin", "site"]


def test_main_orders_by_time_then_seq(monkeypatch, capsys):
    rows = [{"layer": "mirror", "request_id": RID, "ts": "2", "seq": 2},
            {"layer": "edge", "request_id": RID, "ts": "1"},
            {"layer": "mirror", "request_id": RID, "ts": "2", "seq": 1}]
    monkeypatch.setattr(tq, "from_raw", lambda *a, **k: list(rows))
    assert tq.main([RID, "--raw", "--expect", "edge,mirror"]) == 0
    out = [json.loads(l) for l in capsys.readouterr().out.splitlines()]
    assert [(r["layer"], r.get("seq")) for r in out] == [("edge", None), ("mirror", 1), ("mirror", 2)]


def test_container_logs_are_labelled_by_container_not_legacy_source():
    line = json.dumps({"source": "site", "event": "http.request", "request_id": RID})
    rows = tq.parse_lines(line, RID, tq.container_layer("commercial-acceptance-control"), force_layer=True)
    assert rows[0]["layer"] == "control" and rows[0]["source"] == "site"
    assert tq.container_layer("chatshare-public-benefit-mirror-1") == "mirror"
