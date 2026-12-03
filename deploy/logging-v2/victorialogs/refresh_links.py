#!/usr/bin/env python3
"""Keep <links dir>/<container name> -> /var/lib/docker/containers/<current id>.

Vector reads ``/links/*/*-json.log*``; the directory name is the container name.
When a container is recreated its id changes; this script retargets the link
atomically (``os.replace``), so Vector starts reading the new file from its first
line without a config change or a Vector restart.

Selection is by explicit name list per environment (``names.<env>.txt`` next to
this script, one name or ``re:<regex>`` per line). Run on the host as root:

    refresh_links.py --env acceptance [--names FILE] [--links DIR] [--dry-run]
    refresh_links.py --env production --i-mean-production [...]

Rules:
* acceptance refuses any name containing ``production``;
* production refuses to run without ``--i-mean-production`` and refuses names
  that do not contain ``production``;
* containers that are not running keep their old link (rows stop; the freshness
  check reports it), links for names no longer selected are left in place and
  reported, never deleted;
* output is one JSON line; no ids beyond the 12-char prefix.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import socket
import sys
import time
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
CONTAINERS = "/var/lib/docker/containers"
DOCKER_SOCK = "/var/run/docker.sock"


class _UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path: str):
        super().__init__("localhost", timeout=20)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(20)
        self.sock.connect(self._path)


def docker_running(sock_path: str = DOCKER_SOCK) -> dict[str, str]:
    """name -> full id of running containers (Docker Engine API over the unix socket)."""
    conn = _UnixHTTP(sock_path)
    try:
        conn.request("GET", "/v1.45/containers/json?filters=" + quote(json.dumps({"status": ["running"]})))
        r = conn.getresponse()
        body = r.read()
        if r.status != 200:
            raise RuntimeError(f"docker_api_{r.status}")
    finally:
        conn.close()
    out = {}
    for c in json.loads(body):
        for n in c.get("Names") or []:
            out[n.lstrip("/")] = c["Id"]
    return out


def load_selectors(path: Path) -> list[str]:
    sel = []
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            sel.append(line)
    if not sel:
        raise SystemExit(f"refused: empty name list {path}")
    return sel


def select(selectors: list[str], running: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """Return (name -> id for selected running containers, selectors with no running match)."""
    chosen: dict[str, str] = {}
    missing = []
    for s in selectors:
        if s.startswith("re:"):
            rx = re.compile(s[3:])
            hits = {n: i for n, i in running.items() if rx.fullmatch(n)}
        else:
            hits = {s: running[s]} if s in running else {}
        if not hits:
            missing.append(s)
        chosen.update(hits)
    return chosen, missing


def check_env_names(env: str, names: list[str]) -> None:
    for n in names:
        if env == "acceptance" and "production" in n:
            raise SystemExit(f"refused: production name in acceptance list: {n}")
        if env == "production" and "production" not in n:
            raise SystemExit(f"refused: non-production name in production list: {n}")
        if "/" in n or n.startswith(".") or not n:
            raise SystemExit(f"refused: bad name {n!r}")


def ensure_link(links: Path, name: str, cid: str, dry_run: bool) -> str:
    """Point links/name at the container dir. Returns created|retargeted|ok."""
    link = links / name
    target = f"{CONTAINERS}/{cid}"
    try:
        current = os.readlink(link)
    except FileNotFoundError:
        current = None
    except OSError:
        raise SystemExit(f"refused: {link} exists and is not a symlink")
    if current == target:
        return "ok"
    if not dry_run:
        tmp = links / f".{name}.{os.getpid()}.tmp"
        os.symlink(target, tmp)
        os.replace(tmp, link)  # atomic on the same filesystem
    return "created" if current is None else "retargeted"


def refresh(env: str, selectors: list[str], links: Path, running: dict[str, str], dry_run: bool = False) -> dict:
    chosen, missing = select(selectors, running)
    check_env_names(env, list(chosen))
    if not dry_run:
        links.mkdir(mode=0o755, parents=True, exist_ok=True)
    changes = {}
    for name in sorted(chosen):
        r = ensure_link(links, name, chosen[name], dry_run)
        if r != "ok":
            changes[name] = {"action": r, "id": chosen[name][:12]}
    present = sorted(p.name for p in links.iterdir() if not p.name.startswith(".")) if links.exists() else []
    return {
        "t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "env": env,
        "selected": len(chosen),
        "changes": changes,
        "not_running": missing,
        "stale_links": [p for p in present if p not in chosen],
        "dry_run": dry_run,
    }


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--env", required=True, choices=["acceptance", "production"])
    p.add_argument("--i-mean-production", action="store_true")
    p.add_argument("--names", type=Path)
    p.add_argument("--links", type=Path)
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args(argv)
    if a.env == "production" and not a.i_mean_production:
        print("refused: production needs --i-mean-production", file=sys.stderr)
        return 2
    names = a.names or HERE / f"names.{a.env}.txt"
    links = a.links or Path(f"/opt/logging-v2-{a.env}/links")
    out = refresh(a.env, load_selectors(names), links, docker_running(), a.dry_run)
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
