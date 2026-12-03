#!/usr/bin/env python3
"""Logging v2 freshness check (M4): is every selected container still being collected?

Findings, one JSON line each; exit 1 if any ALERT, so the systemd unit shows failed:

* ``not_collected``: a selected container is running but its link is missing or
  points at an old container id (refresher stuck or not installed).
* ``ingest_lag``: the container's json log was written more than N minutes after
  the newest row VictoriaLogs has for that container (Vector stalled, dropped the
  file, or the pipeline filters everything it writes).
* ``silent`` (optional, per name via --silence NAME=MINUTES): no row at all for
  that container in the last MINUTES, even if its log file is quiet too.
* ``vl_unreachable``: VictoriaLogs did not answer.

Compares host file mtimes with VictoriaLogs ``max(_time)`` per container over
both stores. Only counts, names, 12-char id prefixes and timestamps are printed.

    check_freshness.py --env acceptance [--lag-minutes 15] [--silence NAME=MIN ...]
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import refresh_links  # noqa: E402

CONTAINERS = "/var/lib/docker/containers"
DEFAULT_STORES = {"acceptance": ["http://127.0.0.1:9428", "http://127.0.0.1:9429"],
                  "production": ["http://127.0.0.1:9438", "http://127.0.0.1:9439"]}


def parse_time(s: str) -> float:
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # VictoriaLogs returns nanoseconds; datetime handles at most microseconds.
    if "." in s:
        head, rest = s.split(".", 1)
        frac = "".join(ch for ch in rest if ch.isdigit())
        tz = rest[len(frac):]
        s = f"{head}.{frac[:6]}{tz}"
    return datetime.fromisoformat(s).timestamp()


def vl_last_seen(base: str, window: str = "3d", timeout: float = 30.0) -> dict[str, float]:
    """container -> newest _time (epoch seconds) in one VictoriaLogs store."""
    q = f"_time:{window} | stats by (container) max(_time) as last"
    data = urllib.parse.urlencode({"query": q}).encode()
    with urllib.request.urlopen(base + "/select/logsql/query", data=data, timeout=timeout) as r:
        out = {}
        for line in r.read().decode().splitlines():
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            name, last = row.get("container"), row.get("last")
            if name and last:
                out[name] = max(out.get(name, 0.0), parse_time(last))
        return out


def log_mtime(cid: str) -> float | None:
    files = glob.glob(f"{CONTAINERS}/{cid}/{cid}-json.log*")
    return max((os.stat(f).st_mtime for f in files), default=None)


def link_target_id(links: Path, name: str) -> str | None:
    try:
        return os.path.basename(os.readlink(links / name))
    except OSError:
        return None


def check(env, selectors, links, running, last_seen, mtime_of, now, lag_minutes, silence):
    findings = []
    chosen, _missing = refresh_links.select(selectors, running)
    for name in sorted(chosen):
        cid = chosen[name]
        target = link_target_id(links, name)
        if target != cid:
            findings.append({"level": "ALERT", "kind": "not_collected", "container": name,
                             "id": cid[:12], "link_id": (target or "")[:12] or None})
            continue
        if last_seen is None:
            continue
        mt = mtime_of(cid)
        seen = last_seen.get(name)
        if mt is not None:
            behind = mt - (seen if seen is not None else 0.0)
            if behind > lag_minutes * 60:
                findings.append({"level": "ALERT", "kind": "ingest_lag", "container": name, "id": cid[:12],
                                 "log_written": _iso(mt), "last_row": _iso(seen) if seen else None,
                                 "lag_min": round(behind / 60, 1) if seen else None})
        limit = silence.get(name)
        if limit is not None and (seen is None or now - seen > limit * 60):
            findings.append({"level": "ALERT", "kind": "silent", "container": name, "id": cid[:12],
                             "last_row": _iso(seen) if seen else None, "limit_min": limit})
    return chosen, findings


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) if ts else None


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--env", required=True, choices=["acceptance", "production"])
    p.add_argument("--names", type=Path)
    p.add_argument("--links", type=Path)
    p.add_argument("--store", action="append", help="VictoriaLogs base URL (repeatable)")
    p.add_argument("--lag-minutes", type=float, default=15.0)
    p.add_argument("--silence", action="append", default=[], help="NAME=MINUTES")
    a = p.parse_args(argv)
    names = a.names or HERE / f"names.{a.env}.txt"
    links = a.links or Path(f"/opt/logging-v2-{a.env}/links")
    stores = a.store or DEFAULT_STORES[a.env]
    silence = {}
    for s in a.silence:
        k, v = s.split("=", 1)
        silence[k] = float(v)
    now = time.time()
    findings = []
    last_seen: dict[str, float] | None = {}
    for base in stores:
        try:
            for k, v in vl_last_seen(base).items():
                last_seen[k] = max(last_seen.get(k, 0.0), v)
        except Exception as exc:  # noqa: BLE001
            findings.append({"level": "ALERT", "kind": "vl_unreachable", "store": base,
                             "error": type(exc).__name__})
    # A store that did not answer makes "newest row" unknowable; report that alone
    # instead of a lag alert for every container.
    if findings:
        last_seen = None
    chosen, more = check(a.env, refresh_links.load_selectors(names), links, refresh_links.docker_running(),
                         last_seen, log_mtime, now, a.lag_minutes, silence)
    findings += more
    for f in findings:
        print(json.dumps({"t": _iso(now), "env": a.env, **f}, sort_keys=True))
    alerts = sum(f["level"] == "ALERT" for f in findings)
    print(json.dumps({"t": _iso(now), "env": a.env, "summary": True, "checked": len(chosen),
                      "alerts": alerts, "lag_minutes": a.lag_minutes}, sort_keys=True))
    return 1 if alerts else 0


if __name__ == "__main__":
    sys.exit(main())
