#!/usr/bin/env python3
"""M5 drill: capture a comparable fingerprint of one drill stack. Prints JSON only, no secrets.

Run ON OVH with `python3 -I capture.py public|commercial OUT.json` as root. It
  * reads the normalized `docker inspect` of every service (same normalization as
    release_swap.py: env values hashed, own aliases dropped);
  * sends a fixed probe set from INSIDE the stack's network namespace (a throwaway
    `docker run --rm --network container:<holder>` with the stack's own image) and
    records status + sha256 of each response body, twice, so volatile probes show up;
  * hashes every SQLite DB in the state dirs: schema hash, and per-table row hash
    (sorted rows) for business tables; tables matching LOG_TABLES are listed with
    their row count only (telemetry/log rows are expected to change on every request);
  * lists every file in the state dirs with size and sha256 (SQLite files are also
    covered by the logical hashes above, which is what matters for byte identity of
    the *data*: a SQLite file's bytes change on checkpoint even with identical rows).
"""
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_swap as rs  # noqa: E402

STACKS = {
    "public": {
        "holder": "lv2drill-public-holder",
        "probe_image": "chatshare-public-mirror:oomfix-241ce338da202af70bd9a5e858a086dce9114051",
        "services": ["lv2drill-public-site", "lv2drill-public-mirror"],
        "state": ["/home/ubuntu/lv2drill/public/site-state", "/home/ubuntu/lv2drill/public/mirror-state"],
        "probes": [
            ("site /", "127.0.0.1:18971", "GET", "/", "site.lv2drill.invalid", {"accept": "text/html"}),
            ("site /capacity", "127.0.0.1:18971", "GET", "/capacity", "site.lv2drill.invalid", {}),
            ("site /static/app.css", "127.0.0.1:18971", "GET", "/static/app.css", "site.lv2drill.invalid", {}),
            ("site /nope (404)", "127.0.0.1:18971", "GET", "/lv2drill-nope", "site.lv2drill.invalid",
             {"accept": "text/html"}),
            ("site /identity cross-origin (403)", "127.0.0.1:18971", "POST", "/identity", "site.lv2drill.invalid",
             {"origin": "https://evil.invalid"}),
            ("mirror / no seat", "127.0.0.1:18972", "GET", "/", "mirror.lv2drill.invalid", {"accept": "text/html"}),
            ("mirror /backend-api/me no seat", "127.0.0.1:18972", "GET", "/backend-api/me",
             "mirror.lv2drill.invalid", {}),
            ("mirror /enter bad ticket", "127.0.0.1:18972", "GET", "/enter?t=lv2drill-invalid",
             "mirror.lv2drill.invalid", {"accept": "text/html"}),
        ],
    },
    "commercial": {
        "holder": "lv2drill-commercial-holder",
        "probe_image": "chatshare-mirror:v4.0.0-production.20261102.4",
        "services": ["lv2drill-commercial-control", "lv2drill-commercial-mirror", "lv2drill-commercial-site"],
        "state": ["/home/ubuntu/lv2drill/commercial/control-state", "/home/ubuntu/lv2drill/commercial/mirror-state",
                  "/home/ubuntu/lv2drill/commercial/business-state"],
        "probes": [
            ("site /", "127.0.0.1:8920", "GET", "/", "site.lv2drill.invalid", {"accept": "text/html"}),
            ("site /plans", "127.0.0.1:8920", "GET", "/plans", "site.lv2drill.invalid", {"accept": "text/html"}),
            ("site /healthz", "127.0.0.1:8920", "GET", "/healthz", "site.lv2drill.invalid", {}),
            ("site /api/session", "127.0.0.1:8920", "GET", "/api/session", "site.lv2drill.invalid", {}),
            ("site /nope (404)", "127.0.0.1:8920", "GET", "/lv2drill-nope", "site.lv2drill.invalid",
             {"accept": "text/html"}),
            ("control / no auth", "127.0.0.1:18982", "GET", "/", "control.lv2drill.invalid", {}),
            ("control /v1/capacity no auth", "127.0.0.1:18982", "GET", "/v1/capacity?tier=plus",
             "control.lv2drill.invalid", {}),
            ("mirror / no seat", "127.0.0.1:18980", "GET", "/", "mirror.lv2drill.invalid", {"accept": "text/html"}),
            ("mirror /backend-api/me no seat", "127.0.0.1:18980", "GET", "/backend-api/me",
             "mirror.lv2drill.invalid", {}),
            ("mirror /enter bad ticket", "127.0.0.1:18980", "GET", "/enter?t=lv2drill-invalid",
             "mirror.lv2drill.invalid", {"accept": "text/html"}),
        ],
    },
}
LOG_TABLES = re.compile(r"(^|_)(log|logs|events?|telemetry|spans?|metrics?|rollup|access|requests?|audit_events|"
                        r"outbox|heartbeats?|observations?|samples?|snapshots?|probes?|health)(_|$)|^sqlite_", re.I)

PROBE_SCRIPT = r'''
import hashlib, http.client, json, sys
out = []
for name, addr, method, path, host, headers in json.loads(sys.argv[1]):
    h, p = addr.split(":")
    row = {"probe": name}
    for i in (1, 2):
        try:
            c = http.client.HTTPConnection(h, int(p), timeout=15)
            c.request(method, path, headers={"host": host, **headers})
            r = c.getresponse(); body = r.read()
            row[f"status{i}"] = r.status
            row[f"sha{i}"] = hashlib.sha256(body).hexdigest()
            row[f"bytes{i}"] = len(body)
            row[f"rid{i}"] = bool(r.getheader("x-request-id"))
            c.close()
        except Exception as e:
            row[f"status{i}"] = "error:" + type(e).__name__
    out.append(row)
print(json.dumps(out))
'''


def sh(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, check=True, **kw).stdout


def probes(stack):
    out = sh(["docker", "run", "--rm", "--network", "container:" + stack["holder"], "--cpus", "0.25",
              "--memory", "128m", "--entrypoint", "python", stack["probe_image"], "-I", "-c", PROBE_SCRIPT,
              json.dumps(stack["probes"])])
    return json.loads(out)


def sqlite_fingerprint(path):
    # Copy first (sqlite backup API) so a live writer is never blocked and WAL content is included.
    with tempfile.TemporaryDirectory(dir="/home/ubuntu/lv2drill") as td:
        snap = Path(td) / "snap.sqlite3"
        src = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        dst = sqlite3.connect(snap)
        src.backup(dst)
        src.close()
        schema = dst.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name").fetchall()
        tables = {}
        for (name,) in dst.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
            n = dst.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
            if LOG_TABLES.search(name):
                tables[name] = {"rows": n, "class": "log"}
                continue
            h = hashlib.sha256()
            for row in sorted(repr(r) for r in dst.execute(f'SELECT * FROM "{name}"')):
                h.update(row.encode())
                h.update(b"\n")
            # Per-row hashes keyed by rowid, so AFTER can show "rows that existed BEFORE are
            # unchanged" separately from "rows written while v2 was live".
            def _cols(cur):
                return [d[0] for d in cur.description]
            try:
                cur = dst.execute(f'SELECT rowid AS __rowid, * FROM "{name}"')
                cols = _cols(cur)[1:]
                per_row = {str(r[0]): {c: hashlib.sha256(repr(v).encode()).hexdigest()[:12] for c, v in zip(cols, r[1:], strict=False)}
                           for r in cur}
            except sqlite3.OperationalError:  # WITHOUT ROWID: key = full-row hash
                cur = dst.execute(f'SELECT * FROM "{name}"')
                cols = _cols(cur)
                per_row = {hashlib.sha256(repr(r).encode()).hexdigest()[:16]:
                           {c: hashlib.sha256(repr(v).encode()).hexdigest()[:12] for c, v in zip(cols, r, strict=False)} for r in cur}
            tables[name] = {"rows": n, "class": "business", "sha": h.hexdigest()[:20], "row_sha": per_row}
        dst.close()
    return {"schema_sha": hashlib.sha256(repr(schema).encode()).hexdigest()[:20],
            "user_version": None, "tables": tables}


def files(root):
    out = {}
    for dirpath, _, names in os.walk(root):
        for n in names:
            p = Path(dirpath) / n
            if p.is_symlink() or not p.is_file():
                continue
            h = hashlib.sha256(p.read_bytes()).hexdigest()[:20]
            out[str(p.relative_to(root))] = {"size": p.stat().st_size, "sha": h, "mode": oct(p.stat().st_mode & 0o777)}
    return out


def main():
    which, dest = sys.argv[1], sys.argv[2]
    stack = STACKS[which]
    result = {"stack": which, "inspect": {}, "probes": probes(stack), "sqlite": {}, "files": {}}
    for name in stack["services"]:
        c = json.loads(sh(["docker", "inspect", name]))[0]
        result["inspect"][name] = {"normalized": rs.normalize(c), "running": c["State"]["Running"],
                                   "revision": (c["Config"].get("Labels") or {}).get(rs.REVISION, "")[:8],
                                   "restarts": c.get("RestartCount")}
    for root in stack["state"]:
        result["files"][root] = files(root)
        for rel in sorted(result["files"][root]):
            if rel.endswith((".sqlite3", ".sqlite", ".db")):
                result["sqlite"][f"{root}/{rel}"] = sqlite_fingerprint(f"{root}/{rel}")
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(result, f, indent=1, sort_keys=True)
    print(json.dumps({"captured": which, "probes": len(result["probes"]), "dbs": len(result["sqlite"]),
                      "files": sum(len(v) for v in result["files"].values())}))


if __name__ == "__main__":
    main()
