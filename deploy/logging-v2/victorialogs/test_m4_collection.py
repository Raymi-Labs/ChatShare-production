"""Unit tests for refresh_links.py and check_freshness.py (M4). No Docker, no network:
the Docker API is replaced by a dict and VictoriaLogs by a local HTTP stub."""
import http.server
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import check_freshness as cf  # noqa: E402
import refresh_links as rl  # noqa: E402

A = "a" * 64
B = "b" * 64
C = "c" * 64


def names_file(tmp_path, *lines):
    p = tmp_path / "names.txt"
    p.write_text("# comment\n" + "\n".join(lines) + "\n\n")
    return p


# ---------------------------------------------------------------- refresh_links

def test_creates_and_retargets_links_atomically(tmp_path):
    links = tmp_path / "links"
    out = rl.refresh("acceptance", ["app-acceptance-1"], links, {"app-acceptance-1": A, "other": B})
    assert out["changes"] == {"app-acceptance-1": {"action": "created", "id": A[:12]}}
    assert os.readlink(links / "app-acceptance-1") == f"/var/lib/docker/containers/{A}"
    assert "other" not in os.listdir(links)
    # recreated container -> new id -> link retargeted, nothing else left behind
    out = rl.refresh("acceptance", ["app-acceptance-1"], links, {"app-acceptance-1": B})
    assert out["changes"] == {"app-acceptance-1": {"action": "retargeted", "id": B[:12]}}
    assert os.readlink(links / "app-acceptance-1") == f"/var/lib/docker/containers/{B}"
    assert sorted(os.listdir(links)) == ["app-acceptance-1"]
    # idempotent
    out = rl.refresh("acceptance", ["app-acceptance-1"], links, {"app-acceptance-1": B})
    assert out["changes"] == {}


def test_not_running_keeps_old_link_and_reports(tmp_path):
    links = tmp_path / "links"
    rl.refresh("acceptance", ["svc"], links, {"svc": A})
    out = rl.refresh("acceptance", ["svc"], links, {})
    assert out["not_running"] == ["svc"]
    assert out["stale_links"] == ["svc"]
    assert os.readlink(links / "svc").endswith(A)  # never deleted


def test_regex_selector_matches_whole_name(tmp_path):
    chosen, missing = rl.select(["re:logging-v2-sim-.*-1", "absent"],
                                {"logging-v2-sim-a-1": A, "logging-v2-sim-b-1": B, "xlogging-v2-sim-c-1": C})
    assert sorted(chosen) == ["logging-v2-sim-a-1", "logging-v2-sim-b-1"]
    assert missing == ["absent"]


def test_acceptance_refuses_production_names(tmp_path):
    with pytest.raises(SystemExit, match="production name in acceptance"):
        rl.refresh("acceptance", ["re:.*"], tmp_path / "l", {"commercial-production-site": A})
    assert not (tmp_path / "l" / "commercial-production-site").exists()


def test_production_refuses_non_production_names_and_needs_flag(tmp_path, capsys):
    with pytest.raises(SystemExit, match="non-production name"):
        rl.refresh("production", ["re:.*"], tmp_path / "l", {"commercial-acceptance-site": A})
    nf = names_file(tmp_path, "commercial-production-site")
    assert rl.main(["--env", "production", "--names", str(nf), "--links", str(tmp_path / "l")]) == 2
    assert "i-mean-production" in capsys.readouterr().err


def test_refuses_path_tricks_and_non_symlink(tmp_path):
    with pytest.raises(SystemExit, match="bad name"):
        rl.check_env_names("acceptance", ["../etc"])
    links = tmp_path / "links"
    links.mkdir()
    (links / "svc").mkdir()
    with pytest.raises(SystemExit, match="not a symlink"):
        rl.refresh("acceptance", ["svc"], links, {"svc": A})


def test_dry_run_writes_nothing(tmp_path):
    links = tmp_path / "links"
    out = rl.refresh("acceptance", ["svc"], links, {"svc": A}, dry_run=True)
    assert out["changes"]["svc"]["action"] == "created"
    assert not links.exists()


def test_name_lists_in_repo_respect_their_env():
    acc = rl.load_selectors(HERE / "names.acceptance.txt")
    prod = rl.load_selectors(HERE / "names.production.txt")
    assert len(acc) == 9 and not any("production" in n for n in acc)
    assert prod and all("production" in n for n in prod)
    assert not any(("-before-" in n or "-failed-" in n) for n in prod)


def test_empty_list_refused(tmp_path):
    with pytest.raises(SystemExit, match="empty"):
        rl.load_selectors(names_file(tmp_path))


# ---------------------------------------------------------------- check_freshness

def _check(tmp_path, running, links_map, last_seen, mtimes, lag=15, silence=None, now=None):
    links = tmp_path / "links"
    links.mkdir(exist_ok=True)
    for name, cid in links_map.items():
        os.symlink(f"/var/lib/docker/containers/{cid}", links / name)
    now = now or time.time()
    return cf.check("acceptance", list(running), links, running, last_seen,
                    lambda cid: mtimes.get(cid), now, lag, silence or {})


def test_fresh_container_has_no_findings(tmp_path):
    now = time.time()
    _, f = _check(tmp_path, {"svc": A}, {"svc": A}, {"svc": now - 60}, {A: now - 30}, now=now)
    assert f == []


def test_missing_or_old_link_is_not_collected(tmp_path):
    now = time.time()
    _, f = _check(tmp_path, {"one": A, "two": B}, {"two": C}, {}, {}, now=now)
    kinds = {(x["container"], x["kind"]) for x in f}
    assert kinds == {("one", "not_collected"), ("two", "not_collected")}
    two = next(x for x in f if x["container"] == "two")
    assert two["id"] == B[:12] and two["link_id"] == C[:12]


def test_log_written_long_after_last_row_is_ingest_lag(tmp_path):
    now = time.time()
    _, f = _check(tmp_path, {"svc": A}, {"svc": A}, {"svc": now - 3600}, {A: now - 10}, lag=15, now=now)
    assert [x["kind"] for x in f] == ["ingest_lag"]
    assert f[0]["lag_min"] == pytest.approx(59.8, abs=0.2)
    # within the window -> fine
    (tmp_path / "b").mkdir()
    _, f = _check(tmp_path / "b", {"svc": A}, {"svc": A}, {"svc": now - 600}, {A: now - 10}, lag=15, now=now)
    assert f == []


def test_never_seen_container_that_writes_is_ingest_lag(tmp_path):
    now = time.time()
    _, f = _check(tmp_path, {"svc": A}, {"svc": A}, {}, {A: now}, now=now)
    assert f[0]["kind"] == "ingest_lag" and f[0]["last_row"] is None


def test_quiet_container_is_fine_unless_silence_threshold(tmp_path):
    now = time.time()
    # file not written for 2h, last row 2h ago: no lag
    _, f = _check(tmp_path, {"svc": A}, {"svc": A}, {"svc": now - 7200}, {A: now - 7200}, now=now)
    assert f == []
    (tmp_path / "s").mkdir()
    _, f = _check(tmp_path / "s", {"svc": A}, {"svc": A}, {"svc": now - 7200}, {A: now - 7200},
                  silence={"svc": 60}, now=now)
    assert [x["kind"] for x in f] == ["silent"]


def test_unknown_last_seen_skips_lag(tmp_path):
    now = time.time()
    _, f = _check(tmp_path, {"svc": A}, {"svc": A}, None, {A: now}, now=now)
    assert f == []


class _Stub(http.server.BaseHTTPRequestHandler):
    rows = []

    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length", 0)))
        body = "\n".join(json.dumps(r) for r in self.rows).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def stub():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield srv
    srv.shutdown()


def test_vl_last_seen_parses_nanosecond_times(stub):
    _Stub.rows = [{"container": "svc", "last": "2026-11-03T08:00:00.123456789Z"},
                  {"container": "other", "last": "2026-11-03T07:00:00Z"}]
    got = cf.vl_last_seen(f"http://127.0.0.1:{stub.server_address[1]}")
    assert got["svc"] == pytest.approx(cf.parse_time("2026-11-03T08:00:00.123456Z"))
    assert got["other"] < got["svc"]


def test_main_end_to_end_with_stub(tmp_path, stub, monkeypatch, capsys):
    now = time.time()
    links = tmp_path / "links"
    links.mkdir()
    os.symlink(f"/var/lib/docker/containers/{A}", links / "fresh")
    os.symlink(f"/var/lib/docker/containers/{C}", links / "moved")
    _Stub.rows = [{"container": "fresh", "last": cf._iso(now - 30)}]
    monkeypatch.setattr(cf.refresh_links, "docker_running", lambda: {"fresh": A, "moved": B})
    monkeypatch.setattr(cf, "log_mtime", lambda cid: now - 5)
    nf = names_file(tmp_path, "fresh", "moved")
    base = f"http://127.0.0.1:{stub.server_address[1]}"
    rc = cf.main(["--env", "acceptance", "--names", str(nf), "--links", str(links), "--store", base])
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert rc == 1
    assert [x.get("kind") for x in lines if not x.get("summary")] == ["not_collected"]
    assert lines[-1]["alerts"] == 1 and lines[-1]["checked"] == 2


def test_main_unreachable_store_alerts_once(tmp_path, monkeypatch, capsys):
    links = tmp_path / "links"
    links.mkdir()
    os.symlink(f"/var/lib/docker/containers/{A}", links / "svc")
    monkeypatch.setattr(cf.refresh_links, "docker_running", lambda: {"svc": A})
    monkeypatch.setattr(cf, "log_mtime", lambda cid: time.time())
    nf = names_file(tmp_path, "svc")
    rc = cf.main(["--env", "acceptance", "--names", str(nf), "--links", str(links), "--store", "http://127.0.0.1:9"])
    kinds = [json.loads(x).get("kind") for x in capsys.readouterr().out.splitlines()]
    assert rc == 1 and kinds[:-1] == ["vl_unreachable"]
