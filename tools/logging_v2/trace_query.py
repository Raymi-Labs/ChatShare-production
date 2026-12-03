#!/usr/bin/env python3
"""Find every log line for one request number, across layers, in time order.

Two sources:

* ``--vlogs URL`` (default http://127.0.0.1:9428): query VictoriaLogs with
  LogsQL ``request_id:"<id>"`` on the request store, and the diagnostic store
  at ``--vlogs-diag`` (default port 9429).
* ``--raw``: no VictoriaLogs. Reads the raw per-layer logs over SSH — entry
  nginx JSON, origin nginx JSON, and the stdout JSON lines of the named
  containers — and keeps only lines whose request id, trace id (first 16 hex)
  or traceparent matches.

Output: one JSON object per line, sorted by time, with ``layer`` and a short
``what``. Never prints IP fields, cookies or bodies; keys outside an allowlist
are dropped, so a stray secret in a log line cannot reach the terminal.

Exit status: 0 if lines were found in every layer named by ``--expect``,
1 otherwise (so tests and acceptance scripts can assert a complete chain).
"""
from __future__ import annotations

import argparse
import contextlib
import json
import re
import shlex
import subprocess
import sys
import urllib.parse
import urllib.request

REQUEST_ID = re.compile(r"^[0-9a-f]{32}$")
KEEP = ("_time", "ts", "at", "layer", "service", "source", "env", "kind", "category", "event", "evt",
        "request_id", "trace_id", "method", "route", "route_template", "path", "status",
        "upstream_status", "duration_ms", "duration_s", "upstream_ms", "upstream_s", "account_id", "seat", "slot_id",
        "user_id", "email", "error_class", "stage", "reason", "ok", "edge_verified", "seq")


def clean(row: dict) -> dict:
    return {k: row[k] for k in KEEP if k in row and row[k] not in ("", None)}


def layer_of(row: dict, default: str) -> str:
    return str(row.get("layer") or row.get("source") or default)


def sort_key(row: dict):
    for key in ("_time", "ts", "at"):
        value = row.get(key)
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str) and value:
            return value
    return ""


def matches(row: dict, rid: str) -> bool:
    short = rid[:16]
    return (row.get("request_id") == rid or row.get("trace_id") in (rid, short)
            or row.get("trace") == short)


def parse_lines(text: str, rid: str, default_layer: str, force_layer: bool = False):
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and "log" in row and isinstance(row["log"], str):
            try:
                row = json.loads(row["log"])
            except ValueError:
                continue
        if isinstance(row, dict) and matches(row, rid):
            row = clean(row)
            # Raw container logs: the container decides the layer. Control's
            # events carry a legacy source="site", which would mislabel them.
            row["layer"] = default_layer if force_layer else layer_of(row, default_layer)
            out.append(row)
    return out


def from_vlogs(base: str, rid: str, timeout: float = 10):
    query = urllib.parse.urlencode({"query": f'request_id:"{rid}" OR trace_id:"{rid[:16]}"', "limit": "2000"})
    with urllib.request.urlopen(base.rstrip("/") + "/select/logsql/query?" + query, timeout=timeout) as resp:
        return parse_lines(resp.read().decode(), rid, "unknown")


def ssh(host: str, command: str, key: str | None) -> str:
    args = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=12"]
    if key:
        args += ["-o", "IdentitiesOnly=yes", "-i", key]
    result = subprocess.run(args + [host, command], capture_output=True, text=True, timeout=60)
    return result.stdout


def container_layer(name: str) -> str:
    for layer in ("control", "mirror", "site", "ingress"):
        if layer in name:
            return layer
    return name


def from_raw(rid: str, origin: str, entry: str | None, containers: list[str], key: str | None, since: str):
    rows = []
    pattern = shlex.quote(rid[:16])
    if entry:
        rows += parse_lines(ssh(entry, f"sudo -n grep -h {pattern} /var/log/chatshare-edge/acceptance-edge.jsonl 2>/dev/null", None), rid, "edge")
    rows += parse_lines(ssh(origin, f"sudo -n grep -h {pattern} /var/log/chatshare-edge/acceptance-origin.jsonl 2>/dev/null", key), rid, "origin")
    for name in containers:
        cmd = f"sudo -n docker logs --since {shlex.quote(since)} {shlex.quote(name)} 2>&1 | grep -F {pattern}"
        rows += parse_lines(ssh(origin, cmd, key), rid, container_layer(name), force_layer=True)
    return rows


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("request_id")
    p.add_argument("--vlogs", default="http://127.0.0.1:9428")
    p.add_argument("--vlogs-diag", default="http://127.0.0.1:9429")
    p.add_argument("--raw", action="store_true", help="read raw per-layer logs over SSH instead of VictoriaLogs")
    p.add_argument("--origin", default="ubuntu@15.204.47.100")
    p.add_argument("--entry", default=None, help="entry host alias, e.g. chatshare-entry")
    p.add_argument("--key", default=None, help="SSH identity for the origin host")
    p.add_argument("--container", action="append", default=[], help="acceptance container name (repeatable)")
    p.add_argument("--since", default="30m")
    p.add_argument("--expect", default="", help="comma-separated layers that must appear")
    args = p.parse_args(argv)
    rid = args.request_id.strip().lower()
    if not REQUEST_ID.fullmatch(rid):
        print("request_id must be 32 lowercase hex", file=sys.stderr)
        return 2
    if args.raw:
        rows = from_raw(rid, args.origin, args.entry, args.container, args.key, args.since)
    else:
        rows = from_vlogs(args.vlogs, rid)
        with contextlib.suppress(OSError):
            rows += from_vlogs(args.vlogs_diag, rid)
    rows.sort(key=lambda r: (str(sort_key(r)), int(r.get("seq") or 0)))
    for row in rows:
        print(json.dumps(row, ensure_ascii=False, sort_keys=True))
    seen = {r["layer"] for r in rows}
    missing = [x for x in (args.expect.split(",") if args.expect else []) if x and x not in seen]
    print(json.dumps({"request_id": rid, "lines": len(rows), "layers": sorted(seen), "missing": missing},
                     ensure_ascii=False), file=sys.stderr)
    return 1 if missing or not rows else 0


if __name__ == "__main__":
    sys.exit(main())
