"""Test that cs_check exits non-zero when any route returns 500."""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import cs_check  # noqa: E402


class _500Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(500)
        self.end_headers()

    def do_POST(self):
        self.send_response(500)
        self.end_headers()

    def log_message(self, fmt, *args):
        pass


def _start_500_server():
    server = HTTPServer(("127.0.0.1", 0), _500Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, port


def test_bad_route_exits_nonzero(tmp_path):
    server, port = _start_500_server()
    try:
        base = f"http://127.0.0.1:{port}"
        bases = {"commercial": base, "public": base, "mirror": base}
        result = cs_check.run_checks(bases, dry_run=False, out_dir=tmp_path)
        assert result != 0, "expected non-zero exit when routes return 500"
    finally:
        server.shutdown()


def test_bad_route_evidence_records_failures(tmp_path):
    server, port = _start_500_server()
    try:
        base = f"http://127.0.0.1:{port}"
        bases = {"commercial": base, "public": base, "mirror": base}
        cs_check.run_checks(bases, dry_run=False, out_dir=tmp_path)
        lines = (tmp_path / "checks.jsonl").read_text().splitlines()
        checks = [json.loads(line) for line in lines if line]
        assert any(not c["ok"] for c in checks), "evidence should record at least one failure"
        summary = json.loads((tmp_path / "summary.json").read_text())
        assert summary["failed"] > 0
    finally:
        server.shutdown()


def test_dry_run_all_pass(tmp_path):
    bases = {"commercial": "http://127.0.0.1:1", "public": "http://127.0.0.1:1", "mirror": "http://127.0.0.1:1"}
    result = cs_check.run_checks(bases, dry_run=True, out_dir=tmp_path)
    assert result == 0, "dry-run should always exit 0"
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["failed"] == 0
