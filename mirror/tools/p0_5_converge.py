#!/usr/bin/env python3
"""P0.5 per-account checkpoint convergence.

Runs **on the OVH host** as root (it shells out to ``sudo -n docker``).  It does
not change runtime code and never prints cookie/token values: only truncated
hashes, counts, versions and timestamps.

Subcommands::

    p0_5_converge.py inventory [--json]
    p0_5_converge.py scratch-probe ACCOUNT [--candidate both|commercial|public]
    p0_5_converge.py converge ACCOUNT [--apply]
    p0_5_converge.py verify ACCOUNT

Rules follow ``docs/architecture/SINGLE_POOL_DESIGN.md`` P0.5:

1. Freeze both sides (take the control-plane ``runtime_owners`` row and mark it
   ``freezing`` atomically), wait a bounded time for in-flight flows.
2. Probe every candidate (commercial checkpoint, public checkpoint, control DB
   jar) in an isolated scratch state dir.  The probe goes through the real
   ``Gate``/``CheckpointJar`` path; writes land only in scratch.
3. The first candidate with ``identity_state=verified`` and a matching account
   id wins.  If none verifies the account does not re-enter the pool.
4. Atomically install the winning (post-probe) checkpoint into the target state
   root and verify the SHA-256.
5. Retire every other loadable ``*.json`` for the account by renaming it out of
   the glob (``<stem>.retired-<ts>``, no ``.json``).  Nothing is deleted.
6. Release the freeze, let the target process claim, then run a production
   probe through ``/internal/probe``.  Verified -> active.  Otherwise roll back.

The post-probe scratch file is used for installation because the probe can
rotate the session token; copying the pre-probe file would install a stale
credential.  This is the "rollback has a cost" window called out in P0.5.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

# --------------------------------------------------------------------------
# Environment (override with P05_* variables when the layout moves).

COMMERCIAL_ROOT = os.environ.get(
    "P05_COMMERCIAL_ROOT", "/opt/chatshare-commercial-production/state")
PUBLIC_ROOT = os.environ.get(
    "P05_PUBLIC_ROOT",
    "/home/ubuntu/chatshare-public-benefit/production/mirror-state")
CONTROL_DB = os.environ.get(
    "P05_CONTROL_DB", COMMERCIAL_ROOT + "/mirror.sqlite3")
PUBLIC_DB = os.environ.get(
    "P05_PUBLIC_DB",
    "/home/ubuntu/chatshare-public-benefit/production/site-state/public.sqlite3")

COMMERCIAL_CONTAINER = os.environ.get(
    "P05_COMMERCIAL_CONTAINER", "commercial-production-mirror")
PUBLIC_CONTAINER = os.environ.get(
    "P05_PUBLIC_CONTAINER", "chatshare-public-production-mirror-1")
CONTROL_CONTAINER = os.environ.get(
    "P05_CONTROL_CONTAINER", "commercial-production-control")

COMMERCIAL_INNER = os.environ.get("P05_COMMERCIAL_INNER", "/state")
PUBLIC_INNER = os.environ.get("P05_PUBLIC_INNER", "/public-state")

SIDES = {
    "commercial": {
        "root": COMMERCIAL_ROOT,
        "inner": COMMERCIAL_INNER,
        "container": COMMERCIAL_CONTAINER,
    },
    "public": {
        "root": PUBLIC_ROOT,
        "inner": PUBLIC_INNER,
        "container": PUBLIC_CONTAINER,
    },
}

# A public-side checkpoint written inside this window means a live writer we
# cannot freeze (the public health loop is not routed through the control
# plane yet).  Convergence is refused rather than racing it.
LIVE_WRITER_SECONDS = int(os.environ.get("P05_LIVE_WRITER_SECONDS", "900"))
# Bounded wait after taking ownership, for in-flight probes/requests to end.
# Must exceed the mirror's owner heartbeat (40s): only the heartbeat's failed
# renew drops an already-built worker.  A 10s wait left the old worker alive,
# so the production probe reused its stale jar and ignored the new checkpoint.
FREEZE_WAIT_SECONDS = int(os.environ.get("P05_FREEZE_WAIT_SECONDS", "50"))
# After releasing the freeze the mirror keeps a short "blocked" cache from the
# 409 it saw while frozen; probing sooner returns {"state": "absent"}.  Wait
# past that window (mirror OWNER_BLOCKED_SECONDS = 10).
RELEASE_SETTLE_SECONDS = int(os.environ.get("P05_RELEASE_SETTLE_SECONDS", "15"))
PROBE_ATTEMPTS = int(os.environ.get("P05_PROBE_ATTEMPTS", "4"))
# runtime_owners lease used while frozen.
FREEZE_TTL_SECONDS = int(os.environ.get("P05_FREEZE_TTL_SECONDS", "600"))
INSTANCE_ID = os.environ.get("P05_INSTANCE", "p0.5-converge")

DOCKER = os.environ.get("P05_DOCKER", "sudo -n docker").split()


# --------------------------------------------------------------------------
# Small helpers.


def sh(argv, *, input_text=None, timeout=180):
    return subprocess.run(
        argv, input=input_text, text=True, capture_output=True, timeout=timeout)


def docker_exec(container, argv, *, env=None, input_text=None, timeout=180):
    cmd = DOCKER + ["exec", "-i", "-u", "0"]
    for key, value in (env or {}).items():
        cmd += ["-e", f"{key}={value}"]
    cmd += [container] + list(argv)
    return sh(cmd, input_text=input_text, timeout=timeout)


def exec_python(container, script, *, env=None, timeout=240):
    result = docker_exec(
        container, ["python", "-"], env=env, input_text=script, timeout=timeout)
    return result


def payload(result):
    """Last P05JSON line from a container payload."""
    for line in reversed((result.stdout or "").splitlines()):
        if line.startswith("P05JSON:"):
            try:
                return json.loads(line[len("P05JSON:"):])
            except ValueError:
                return {"error": "bad_payload_json"}
    return {"error": "no_payload_json", "stderr": (result.stderr or "")[-300:]}


def session_hashes(cookies):
    """Truncated hashes of session-token cookies.  Never returns values."""
    out = []
    for name in sorted(cookies):
        low = name.lower()
        if "session-token" in low or "session_token" in low:
            digest = hashlib.sha256(str(cookies[name]).encode()).hexdigest()[:12]
            out.append({"name": name, "sha12": digest})
    return out


def combined_session_sha(cookies):
    digest = hashlib.sha256()
    found = False
    for name in sorted(cookies):
        low = name.lower()
        if "session-token" in low or "session_token" in low:
            found = True
            digest.update(name.encode())
            digest.update(b"\0")
            digest.update(str(cookies[name]).encode())
            digest.update(b"\0")
    return digest.hexdigest()[:12] if found else ""


def iso(ts):
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def stamp():
    return datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def checkpoint_files(side):
    """Loadable checkpoint files for a side (``*.json`` only)."""
    root = Path(SIDES[side]["root"]) / "cookie-checkpoints"
    found = []
    if not root.is_dir():
        return found
    for path in sorted(root.glob("*.json")):
        if ".retired-" in path.name or path.name.startswith(".p05-"):
            continue
        try:
            data = json.loads(path.read_text())
            identity = data.get("identity") or {}
            cookies = data.get("cookies") or {}
            expires = data.get("expires") or {}
        except Exception:
            found.append({"side": side, "path": str(path), "error": "unreadable"})
            continue
        stat = path.stat()
        found.append({
            "side": side,
            "path": str(path),
            "name": path.name,
            "account_id": str(identity.get("account_id") or ""),
            "version": identity.get("version"),
            "binding_version": identity.get("binding_version"),
            "origin": identity.get("origin"),
            "cookies": len(cookies),
            "expires": len(expires),
            "mtime": int(stat.st_mtime),
            "size": stat.st_size,
            "session": session_hashes(cookies),
            "session_sha12": combined_session_sha(cookies),
        })
    return found


def files_for(account_id):
    return [row for row in checkpoint_files_all() if row.get("account_id") == account_id]


def checkpoint_files_all():
    return checkpoint_files("commercial") + checkpoint_files("public")


def query_db(path, sql, args=()):
    import sqlite3
    conn = sqlite3.connect("file:" + str(path) + "?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def control_leases(account_id):
    now = int(time.time())
    pb = query_db(
        CONTROL_DB,
        "SELECT lease_id, expires_at FROM pb_leases"
        " WHERE account_id=? AND released_at IS NULL AND expires_at>?",
        (account_id, now))
    pool = query_db(
        CONTROL_DB,
        "SELECT site, lease_id, expires_at FROM pool_leases"
        " WHERE account_id=? AND released_at IS NULL AND expires_at>?",
        (account_id, now))
    return {"pb_leases": pb, "pool_leases": pool}


def public_leases(account_id, ttl=2700):
    """Active public-site leases (45 min activity window).

    The public site has no ``expires_at`` column; a lease is live while it is
    unreleased and its activity is inside the session TTL.  This is a safety
    check on top of the control-plane criterion, not a replacement for it.
    """
    now = int(time.time())
    try:
        rows = query_db(
            PUBLIC_DB,
            "SELECT lease_id, activity_at FROM pb_leases"
            " WHERE account_id=? AND released_at IS NULL AND activity_at>?",
            (account_id, now - ttl))
    except Exception as exc:  # noqa: BLE001
        return {"error": type(exc).__name__, "leases": []}
    return {"leases": rows}


def runtime_owner(account_id):
    rows = query_db(
        CONTROL_DB,
        "SELECT account_id, instance_id, lease_until, heartbeat_at, state"
        " FROM runtime_owners WHERE account_id=?",
        (account_id,))
    return rows


def account_row(account_id):
    rows = query_db(
        CONTROL_DB,
        "SELECT account_id, tier, purpose, status, egress_id, fingerprint,"
        " serving_revision, binding_revision, slot_id"
        " FROM accounts WHERE account_id=?", (account_id,))
    return rows[0] if rows else None


def credential_version(account_id):
    """The version the control plane will hand the mirror.

    ``CheckpointJar`` keys its file by ``identity = {account_id, version,
    origin}``.  Installing a file with any other version leaves an orphan and
    the probe silently falls back to the DB jar, so convergence asserts this.
    """
    rows = query_db(
        CONTROL_DB,
        "SELECT MAX(version) AS version FROM account_credentials"
        " WHERE account_id=?", (account_id,))
    return int(rows[0]["version"] or 0) if rows else 0


def newest_per_side(account_id):
    """The most recently written checkpoint per side.

    Selection is by **mtime**, not version: historical version files remain on
    disk, and a higher version number does not mean the current writer uses it.
    The active writer writes the file it loaded, so the latest mtime is also the
    live-writer signal used by the preflight gate.
    """
    out = {}
    for row in files_for(account_id):
        side = row["side"]
        if row.get("error"):
            continue
        current = out.get(side)
        if current is None or (row.get("mtime") or 0) > (current.get("mtime") or 0):
            out[side] = row
    return out


# --------------------------------------------------------------------------
# Container payloads.  They never print the cookie jar.

PROBE_SCRIPT = r'''
import asyncio, hashlib, json, os, shutil, sys
from dataclasses import replace
from pathlib import Path


def emit(obj):
    print("P05JSON:" + json.dumps(obj, sort_keys=True))


def session_sha(cookies):
    digest = hashlib.sha256()
    found = False
    for name in sorted(cookies):
        low = name.lower()
        if "session-token" in low or "session_token" in low:
            found = True
            digest.update(name.encode()); digest.update(b"\0")
            digest.update(str(cookies[name]).encode()); digest.update(b"\0")
    return digest.hexdigest()[:12] if found else ""


def load_account_from_db(account_id):
    """Build the probe package straight from the control DB.

    The credentials endpoint only answers `status='active'` accounts.  Paused
    and off accounts still need a read-only probe to decide whether their
    checkpoint can be revived, so this reads the same rows the endpoint would
    (account, egress, latest credential, client profile) without changing any
    status.  Values stay in-process and are never printed.
    """
    import sqlite3
    from mirror.accounts import Account

    path = os.environ.get("P05_CONTROL_DB", "/state/mirror.sqlite3")
    conn = sqlite3.connect("file:" + path + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        account = conn.execute(
            "SELECT * FROM accounts WHERE account_id=?", (account_id,)).fetchone()
        if account is None:
            return None
        cred = conn.execute(
            "SELECT * FROM account_credentials WHERE account_id=?"
            " ORDER BY version DESC LIMIT 1", (account_id,)).fetchone()
        egress = None
        if account["egress_id"]:
            egress = conn.execute(
                "SELECT url, state FROM egress WHERE egress_id=?",
                (account["egress_id"],)).fetchone()
        profile = json.loads(account["client_profile"]) if account["client_profile"] else None
        payload = {
            "account_id": account_id,
            "tier": account["tier"],
            "plan": account["tier"],
            "pool_policy": "legacy",
            "seats": 1,
            "slot_id": account["slot_id"] or "",
            "fingerprint": (profile or {}).get("fingerprint") or account["fingerprint"] or "",
            "proxy": (egress["url"] if egress is not None and egress["state"] != "off" else ""),
            "client": profile,
            "binding_version": int(account["serving_revision"] or 0),
            "binding_revision": int(account["binding_revision"] or 0),
        }
        if cred is not None:
            payload.update({
                "version": int(cred["version"]),
                "session_token_v2": cred["session_token"] or "",
                "access_token": cred["access_token"] or "",
                "jar": json.loads(cred["jar"] or "{}"),
                "cookie_expires": json.loads(cred["cookie_expires"] or "{}"),
                "user_agent": cred["user_agent"] or "",
                "originator": cred["originator"] or "",
            })
        return Account.from_json(payload)
    finally:
        conn.close()


async def main():
    from mirror.accounts import CarpoolAccounts, settings_for
    from mirror.config import load_settings
    from mirror.cookie_checkpoint import CheckpointJar, CheckpointWriter
    from mirror.upstream import Gate

    settings = load_settings()
    account_id = os.environ["P05_ACCOUNT"]
    label = os.environ["P05_LABEL"]
    scratch = Path(os.environ["P05_SCRATCH"])
    candidate = os.environ.get("P05_CANDIDATE", "")
    stage = os.environ.get("P05_STAGE", "")

    registry = CarpoolAccounts(settings.control_origin, settings.control_key)
    account = await registry.get(account_id)
    package_source = "control"
    if account is None and os.environ.get("P05_DB_FALLBACK") == "1":
        account = load_account_from_db(account_id)
        package_source = "db"
    if account is None:
        emit({"candidate": label, "error": "account_absent"})
        return

    if candidate == "DB":
        if not account.cookies:
            emit({"candidate": label, "error": "no_db_credential",
                  "package_source": package_source})
            return
        cookies = dict(account.cookies)
        expires = dict(account.cookie_expires or {})
        version = account.version
        binding = account.binding_version
        origin = settings.upstream_origin
    else:
        data = json.loads(Path(candidate).read_text())
        identity = data["identity"]
        cookies = dict(data["cookies"])
        expires = dict(data.get("expires") or {})
        version = identity["version"]
        binding = identity.get("binding_version", 0)
        origin = identity["origin"]

    writer = CheckpointWriter(scratch)
    identity = {"account_id": account.account_id, "version": version,
                "origin": origin}
    key = hashlib.sha256(
        json.dumps(identity, sort_keys=True).encode()).hexdigest()
    # CheckpointWriter owns <scratch>/cookie-checkpoints, exactly like the
    # production state root.  Seed the scratch jar there.
    path = writer.root / (key + ".json")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump({"identity": identity, "cookies": cookies,
                   "expires": expires}, handle)
        handle.flush(); os.fsync(handle.fileno())

    jar = CheckpointJar(cookies, origin, scratch, account.account_id,
                        version, binding, expires=expires, writer=writer,
                        replace=True, owner="p0.5-scratch")
    gate_settings = replace(settings_for(settings, account), access_token="",
                            state_dir="")
    gate = Gate(gate_settings)
    gate.jar = jar
    try:
        result = await gate.probe()
    finally:
        try:
            await gate.aclose()
        except Exception:
            pass
        try:
            jar.close()
        finally:
            writer.close()

    out = {name: result.get(name) for name in (
        "account_id", "identity_state", "identity_verified", "tier_state",
        "probe_stage", "credential_version", "page", "api", "plan_status",
        "plan_type", "bearer", "probe_timeout", "error", "challenge")}
    out.update(candidate=label, checkpoint_version=version,
               session_sha12=session_sha(cookies),
               package_source=package_source)
    if stage and result.get("identity_state") == "verified":
        shutil.copyfile(path, stage)
        os.chmod(stage, 0o600)
        out["staged"] = True
    else:
        out["staged"] = False
    emit(out)


asyncio.run(main())
'''

FREEZE_SCRIPT = r'''
import json, os, time
from mirror_control import runtime
from mirror_control.db import Db


def emit(obj):
    print("P05JSON:" + json.dumps(obj, sort_keys=True))


account_id = os.environ["P05_ACCOUNT"]
instance = os.environ["P05_INSTANCE"]
ttl = int(os.environ.get("P05_TTL", "600"))
db = Db(os.path.join(os.environ["MIRROR_CONTROL_STATE"], "mirror.sqlite3"))


def take(conn):
    now = int(time.time())
    existing = conn.execute(
        "SELECT instance_id, lease_until FROM runtime_owners WHERE account_id=?",
        (account_id,)).fetchone()
    took_over = None
    if existing is not None:
        held_until = int(existing["lease_until"] if hasattr(existing, "keys")
                         else existing[1])
        holder = str(existing["instance_id"] if hasattr(existing, "keys")
                     else existing[0])
        if held_until > now and holder != instance:
            # Preflight has already proved zero active leases on both sides;
            # a live health-probe worker is the only realistic holder here.
            conn.execute("DELETE FROM runtime_owners WHERE account_id=?",
                         (account_id,))
            took_over = holder
    result = runtime.claim_on(conn, account_id, instance, ttl, now)
    if result.get("claimed"):
        conn.execute(
            "UPDATE runtime_owners SET state='freezing' WHERE account_id=?",
            (account_id,))
    return {"result": result, "took_over": took_over}


emit(db.write_now(take))
'''

RELEASE_SCRIPT = r'''
import json, os, time
from mirror_control import runtime
from mirror_control.db import Db


def emit(obj):
    print("P05JSON:" + json.dumps(obj, sort_keys=True))


account_id = os.environ["P05_ACCOUNT"]
instance = os.environ["P05_INSTANCE"]
db = Db(os.path.join(os.environ["MIRROR_CONTROL_STATE"], "mirror.sqlite3"))
emit(db.write_now(lambda c: runtime.release_on(
    c, account_id, instance, int(time.time()))))
'''

PRODUCTION_PROBE_SCRIPT = r'''
import json, os, urllib.error, urllib.request
from mirror.config import load_settings

settings = load_settings()
port = os.environ.get("MIRROR_PORT", "8899")
body = json.dumps({"account_id": os.environ["P05_ACCOUNT"]}).encode()
request = urllib.request.Request(
    "http://127.0.0.1:%s/internal/probe" % port, data=body,
    headers={"content-type": "application/json",
             "x-mirror-internal-key": settings.control_key})
try:
    with urllib.request.urlopen(request, timeout=90) as response:
        payload = json.loads(response.read().decode())
except urllib.error.HTTPError as exc:
    payload = {"error": "http_%s" % exc.code,
               "body": (exc.read().decode() or "")[:200]}
except Exception as exc:  # noqa: BLE001
    payload = {"error": type(exc).__name__}
print("P05JSON:" + json.dumps(payload, sort_keys=True))
'''

SET_STATUS_SCRIPT = r'''
import json, os, sqlite3


def emit(obj):
    print("P05JSON:" + json.dumps(obj, sort_keys=True))


account_id = os.environ["P05_ACCOUNT"]
status = os.environ["P05_STATUS"]
db = os.path.join(os.environ["MIRROR_CONTROL_STATE"], "mirror.sqlite3")
conn = sqlite3.connect(db, timeout=10)
try:
    conn.execute("BEGIN IMMEDIATE")
    before = conn.execute("SELECT status FROM accounts WHERE account_id=?",
                          (account_id,)).fetchone()
    conn.execute("UPDATE accounts SET status=? WHERE account_id=?",
                 (status, account_id))
    conn.execute("COMMIT")
except Exception:
    conn.execute("ROLLBACK")
    raise
emit({"account_id": account_id, "before": before[0] if before else None,
      "after": status})
'''

MARK_PUBLIC_OWNER_SCRIPT = r'''
import json, os, time
from mirror_control.db import Db


def emit(obj):
    print("P05JSON:" + json.dumps(obj, sort_keys=True))


account_id = os.environ["P05_ACCOUNT"]
public_instance = os.environ["P05_PUBLIC_INSTANCE"]
ttl = int(os.environ.get("P05_PUBLIC_OWNER_TTL", str(10 * 365 * 86400)))
db = Db(os.path.join(os.environ["MIRROR_CONTROL_STATE"], "mirror.sqlite3"))


def mark(conn):
    now = int(time.time())
    conn.execute("DELETE FROM runtime_owners WHERE account_id=?", (account_id,))
    conn.execute(
        "INSERT INTO runtime_owners(account_id, instance_id, lease_until,"
        " heartbeat_at, state) VALUES (?,?,?,?,?)",
        (account_id, public_instance, now + ttl, now, "owned"))
    return {"account_id": account_id, "instance_id": public_instance,
            "lease_until": now + ttl}


emit(db.write_now(mark))
'''

PUBLIC_VERSION_SCRIPT = r'''
import asyncio, json, os
from mirror.accounts import CarpoolAccounts
from mirror.config import load_settings


async def main():
    settings = load_settings()
    registry = CarpoolAccounts(settings.control_origin, settings.control_key)
    account = await registry.get(os.environ["P05_ACCOUNT"])
    print("P05JSON:" + json.dumps({
        "present": account is not None,
        "version": getattr(account, "version", None),
    }))


asyncio.run(main())
'''

CLEAR_OWNER_SCRIPT = r'''
import json, os
from mirror_control.db import Db


def emit(obj):
    print("P05JSON:" + json.dumps(obj, sort_keys=True))


account_id = os.environ["P05_ACCOUNT"]
db = Db(os.path.join(os.environ["MIRROR_CONTROL_STATE"], "mirror.sqlite3"))


def clear(conn):
    deleted = conn.execute(
        "DELETE FROM runtime_owners WHERE account_id=?",
        (account_id,)).rowcount
    return {"deleted": deleted}


emit(db.write_now(clear))
'''


# --------------------------------------------------------------------------
# Commands.


def run_inventory(args):
    rows = checkpoint_files_all()
    by_account = {}
    for row in rows:
        by_account.setdefault(row.get("account_id") or "?", []).append(row)
    accounts = sorted(by_account) if not args.account else [args.account]

    if args.json:
        print(json.dumps({aid: by_account.get(aid, []) for aid in accounts},
                         indent=2, sort_keys=True))
        return 0

    print("ACCOUNT                              SIDE        FILE          VER  BIND  MTIME                 CK  EXP  SESSION_SHA12")
    for account_id in accounts:
        for row in sorted(by_account.get(account_id, []),
                          key=lambda r: (r["side"], -(r.get("version") or 0))):
            if row.get("error"):
                print(f"{account_id}  {row['side']:<10}  {row['path']}  ERROR {row['error']}")
                continue
            print("{aid:<36} {side:<11} {name:<13} {ver:<4} {bind:<5} "
                  "{mtime:<19} {ck:<3} {exp:<4} {sha}".format(
                      aid=account_id,
                      side=row["side"],
                      name=row["name"][:12],
                      ver=str(row.get("version")),
                      bind=str(row.get("binding_version")),
                      mtime=iso(row["mtime"]),
                      ck=row["cookies"],
                      exp=row["expires"],
                      sha=row["session_sha12"]))
    return 0


def probe_candidate(account_id, side, row_or_none, label, *, stage_dir=None,
                    timeout=240):
    """Probe one candidate in the commercial container's scratch state.

    Every probe runs there because that container has the control DB mounted
    (``/state/mirror.sqlite3``): paused/off accounts can then be probed with a
    read-only DB package even though their credentials endpoint is closed.
    Public candidate files are copied into the container's /tmp; live state is
    never written.
    """
    tag = f"{account_id[:8]}-{label}-{stamp()}-{os.getpid()}"
    container_candidate = f"/tmp/p05-cand-{tag}.json"
    container_stage = f"/tmp/p05-stage-{tag}.json"
    copied = False
    if row_or_none is not None:
        cp = sh(DOCKER + ["cp", row_or_none["path"],
                          f"{COMMERCIAL_CONTAINER}:{container_candidate}"],
                timeout=60)
        if cp.returncode != 0:
            return {"candidate": label, "side": side,
                    "error": "candidate_copy_failed"}
        copied = True
    env = {
        "P05_ACCOUNT": account_id,
        "P05_LABEL": label,
        "P05_SCRATCH": f"/tmp/p05-scratch/{tag}",
        "P05_CANDIDATE": container_candidate if copied else "DB",
        "P05_DB_FALLBACK": "1",
        "P05_CONTROL_DB": "/state/mirror.sqlite3",
    }
    if stage_dir:
        os.makedirs(stage_dir, exist_ok=True)
        env["P05_STAGE"] = container_stage
    result = exec_python(COMMERCIAL_CONTAINER, PROBE_SCRIPT, env=env,
                         timeout=timeout)
    data = payload(result)
    data["side"] = side
    if data.get("staged") and stage_dir:
        host_stage = os.path.join(
            stage_dir, f"{account_id[:8]}-{label}-{stamp()}-{os.getpid()}.json")
        cp = sh(DOCKER + ["cp", f"{COMMERCIAL_CONTAINER}:{container_stage}",
                          host_stage], timeout=60)
        if cp.returncode == 0:
            data["stage_host"] = host_stage
        else:
            data["staged"] = False
            data["error"] = "stage_copy_failed"
    docker_exec(COMMERCIAL_CONTAINER,
                ["sh", "-c", f"rm -f {container_candidate} {container_stage}"])
    return data


def run_scratch_probe(args):
    account_id = args.account
    rows = newest_per_side(account_id)
    candidates = []
    if getattr(args, "file", None):
        path = str(Path(args.file).resolve())
        side = "public" if path.startswith(PUBLIC_ROOT) else "commercial"
        candidates.append((side, {"name": Path(path).name, "path": path,
                                  "account_id": account_id}, "explicit_file"))
    order = ["commercial", "public"]
    if not args.file and args.candidate in ("both", "commercial", "public"):
        selected = order if args.candidate == "both" else [args.candidate]
        for side in selected:
            if side in rows:
                candidates.append((side, rows[side], side + "_checkpoint"))
    if not args.file and args.candidate in ("both", "db"):
        candidates.append(("commercial", None, "control_db_jar"))
    if not candidates:
        print(json.dumps({"account_id": account_id, "error": "no_candidates"}))
        return 1
    results = []
    for side, row, label in candidates:
        data = probe_candidate(account_id, side, row, label,
                               stage_dir=args.stage_dir)
        results.append(data)
    print(json.dumps({"account_id": account_id, "candidates": results},
                     indent=2, sort_keys=True))
    return 0


def _freeze(account_id):
    env = {"P05_ACCOUNT": account_id, "P05_INSTANCE": INSTANCE_ID,
           "P05_TTL": str(FREEZE_TTL_SECONDS)}
    return payload(exec_python(CONTROL_CONTAINER, FREEZE_SCRIPT, env=env))


def _release(account_id):
    env = {"P05_ACCOUNT": account_id, "P05_INSTANCE": INSTANCE_ID}
    return payload(exec_python(CONTROL_CONTAINER, RELEASE_SCRIPT, env=env))


def _production_probe(account_id, container=None):
    env = {"P05_ACCOUNT": account_id}
    return payload(exec_python(container or COMMERCIAL_CONTAINER,
                               PRODUCTION_PROBE_SCRIPT, env=env, timeout=120))


def _set_status(account_id, status):
    env = {"P05_ACCOUNT": account_id, "P05_STATUS": status}
    return payload(exec_python(CONTROL_CONTAINER, SET_STATUS_SCRIPT, env=env))


def _public_instance_id():
    return (Path(PUBLIC_ROOT) / "instance-id").read_text().strip()


def _mark_public_owner(account_id):
    env = {"P05_ACCOUNT": account_id,
           "P05_PUBLIC_INSTANCE": _public_instance_id()}
    return payload(exec_python(CONTROL_CONTAINER, MARK_PUBLIC_OWNER_SCRIPT,
                               env=env))


def _clear_owner(account_id):
    env = {"P05_ACCOUNT": account_id}
    return payload(exec_python(CONTROL_CONTAINER, CLEAR_OWNER_SCRIPT,
                               env=env))


def _public_effective_version(account_id):
    """The credential version the public mirror actually receives.

    The public site asks the control plane first and falls back to its local
    credentials.  Installing at the wrong version leaves an orphan and the
    mirror recreates (or never loads) the other version.  Ask the public
    mirror's own account source instead of assuming which authority wins.
    """
    env = {"P05_ACCOUNT": account_id}
    return payload(exec_python(PUBLIC_CONTAINER, PUBLIC_VERSION_SCRIPT,
                               env=env, timeout=60))


def _set_public_status(account_id, status):
    """Set the public-site local account status (host-side SQLite).

    Used to put a revived Free account back into the public directory.  The
    public site proxies credentials from the control plane, so this only
    controls local visibility/allocation, not credential serving.
    """
    import sqlite3
    conn = sqlite3.connect(PUBLIC_DB, timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        before = conn.execute(
            "SELECT status, revision FROM accounts WHERE account_id=?",
            (account_id,)).fetchone()
        if before is not None:
            conn.execute(
                "UPDATE accounts SET status=?, revision=revision+1"
                " WHERE account_id=?", (status, account_id))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return {"before": before["status"] if before else None,
            "after": status}


#: The only probe fields this tool prints.  Everything else (exit IP, byte
#: counts, raw detail) stays inside the process: reports are hashes, counts,
#: versions and times.
SAFE_PROBE_FIELDS = (
    "account_id", "identity_state", "identity_verified", "tier_state",
    "probe_stage", "credential_version", "page", "api", "plan_status",
    "plan_type", "bearer", "error", "state", "instance_id", "staged",
    "candidate", "side", "checkpoint_version", "session_sha12",
    "package_source",
)


def safe_probe(result):
    return {key: result.get(key) for key in SAFE_PROBE_FIELDS if key in result}


def _install_from_stage(stage_host_path, target_root, account_id,
                        expected_version, journal, ts):
    """Install a staged checkpoint atomically.  Returns the target path."""
    target_dir = Path(target_root) / "cookie-checkpoints"
    data = json.loads(Path(stage_host_path).read_text())
    identity = data.get("identity") or {}
    if identity.get("account_id") != account_id:
        raise RuntimeError("staged identity account mismatch")
    rebound_from = None
    if expected_version and identity.get("version") != expected_version:
        # Historical checkpoints carry the credential version of their era.
        # The mirror keys its jar on the *current* control version, so revive
        # the cookies under that version.  The cookies are the credential;
        # the version is the key/label the target process will look for.
        rebound_from = identity.get("version")
        identity["version"] = expected_version
        data["identity"] = identity
    if expected_version is not None and identity.get("version") != expected_version:
        raise RuntimeError(
            f"staged version {identity.get('version')} != account version "
            f"{expected_version}")
    key = hashlib.sha256(
        json.dumps(identity, sort_keys=True).encode()).hexdigest()
    target = target_dir / (key + ".json")
    # Hash the exact bytes we will write.  Hashing the source file's bytes and
    # comparing them to a re-serialized copy produced false "hash mismatch"
    # failures whenever the source's key order/whitespace differed.
    text = json.dumps(data)
    expected_sha = hashlib.sha256(text.encode()).hexdigest()

    if target.exists():
        backup = target_dir / (target.name[:-5] + ".p05bak-" + ts)
        os.rename(target, backup)
        journal["backups"].append([str(backup), str(target)])

    temp = target_dir / (".p05-install-" + account_id + "-" + ts + ".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, target)
    directory = os.open(target_dir, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    installed_sha = hashlib.sha256(target.read_bytes()).hexdigest()
    # Record before verifying so a failure still rolls this file back.
    journal["installed"] = [str(target), installed_sha]
    journal["rebound_from"] = rebound_from
    if installed_sha != expected_sha:
        raise RuntimeError("installed hash mismatch")
    return target


def _retire_others(account_id, keep_path, journal, ts):
    retired = []
    for row in files_for(account_id):
        if row.get("error"):
            continue
        path = Path(row["path"])
        if keep_path is not None and path == Path(keep_path):
            continue
        new = path.with_name(path.name[:-5] + ".retired-" + ts)
        os.rename(path, new)
        journal["retired"].append([str(path), str(new)])
        retired.append(str(new))
    return retired


def _loadable(account_id):
    return files_for(account_id)


def _rollback(journal, account_id):
    """Best-effort rollback.  Never deletes a checkpoint."""
    notes = []
    installed = journal.get("installed")
    if installed:
        target = Path(installed[0])
        if target.exists():
            os.rename(target, target.with_name(
                target.name[:-5] + ".failed-" + journal["ts"]))
            notes.append("installed checkpoint renamed .failed")
    # journal entries are [backup_path, original_target_path]
    for backup, target in reversed(journal.get("backups", [])):
        if Path(backup).exists() and not Path(target).exists():
            os.rename(backup, target)
            notes.append("restored backup")
    for original, retired in reversed(journal.get("retired", [])):
        if Path(retired).exists():
            os.rename(retired, original)
            notes.append("restored retired")
    if journal.get("public_marker"):
        cleared = _clear_owner(account_id)
        notes.append("public owner marker cleared (%s)" % cleared.get("deleted"))
    else:
        released = _release(account_id)
        notes.append("freeze released" if released.get("released") else
                     "freeze release no-op")
    if journal.get("status_restore"):
        _set_status(account_id, journal["status_restore"])
        notes.append("control status restored to %s"
                     % journal["status_restore"])
    if journal.get("public_status_restore"):
        _set_public_status(account_id, journal["public_status_restore"])
        notes.append("public status restored to %s"
                     % journal["public_status_restore"])
    return notes


def _clean_stage(paths):
    for path in paths:
        try:
            if Path(path).exists():
                os.unlink(path)
        except OSError:
            pass


def _preserve_stage(stage_host, target_root, ts):
    """Keep a verified post-probe artifact when installation failed early.

    The probe may already have rotated the upstream session token, so deleting
    this file would lose the only fresh credential.  It is written without a
    ``.json`` suffix (not loadable) and never deleted.
    """
    if not stage_host or not Path(stage_host).exists():
        return None
    target_dir = Path(target_root) / "cookie-checkpoints"
    target_dir.mkdir(parents=True, exist_ok=True)
    name = Path(stage_host).name
    if not name.endswith(".json"):
        name += ".json"
    destination = target_dir / (name[:-5] + ".failed-" + ts)
    shutil.copyfile(stage_host, destination)
    os.chmod(destination, 0o600)
    return str(destination)


def _stage_host(side, container_stage):
    return (SIDES[side]["root"] + "/cookie-checkpoints/"
            + Path(container_stage).name)


def run_converge(args):
    account_id = args.account
    ts = stamp()
    report = {"account_id": account_id, "apply": bool(args.apply),
              "ts": ts, "steps": []}

    def step(name, **data):
        entry = {"step": name}
        entry.update(data)
        report["steps"].append(entry)
        return entry

    account = account_row(account_id)
    if account is None:
        step("preflight", ok=False, error="account_not_in_control")
        print(json.dumps(report, indent=2, sort_keys=True))
        return 1
    report["account"] = account

    # ---- Preflight (read-only) -------------------------------------------
    leases = control_leases(account_id)
    public = public_leases(account_id)
    owner = runtime_owner(account_id)
    now = int(time.time())
    step("preflight",
         control_pb_leases=len(leases["pb_leases"]),
         control_pool_leases=len(leases["pool_leases"]),
         public_active_leases=len(public.get("leases", [])),
         runtime_owner=owner,
         account_status=account.get("status"))

    if leases["pb_leases"] or leases["pool_leases"]:
        step("abort", reason="in_use_control_leases")
        print(json.dumps(report, indent=2, sort_keys=True))
        return 2
    if public.get("error"):
        step("abort", reason="public_lease_read_failed", error=public["error"])
        print(json.dumps(report, indent=2, sort_keys=True))
        return 2
    if public.get("leases"):
        step("abort", reason="in_use_public_lease",
             leases=[row.get("lease_id") for row in public["leases"]])
        print(json.dumps(report, indent=2, sort_keys=True))
        return 2

    newest = newest_per_side(account_id)
    live = {}
    for side, row in newest.items():
        age = now - int(row.get("mtime") or 0)
        live[side] = {"mtime_age": age, "live_writer": age < LIVE_WRITER_SECONDS}
    report["checkpoints"] = newest
    report["live_writer"] = live
    step("live_writer_check", **live)

    # The public side cannot be frozen through the control plane; a recent
    # public write means a live writer we would race.
    if live.get("public", {}).get("live_writer"):
        step("abort", reason="public_live_writer",
             age=live["public"]["mtime_age"])
        print(json.dumps(report, indent=2, sort_keys=True))
        return 3

    if not newest and not args.from_stage:
        step("abort", reason="no_candidate_checkpoints")
        print(json.dumps(report, indent=2, sort_keys=True))
        return 4

    target_side = args.target
    target_root = SIDES[target_side]["root"]
    target_container = (COMMERCIAL_CONTAINER if target_side == "commercial"
                        else PUBLIC_CONTAINER)

    if not args.apply:
        step("plan", target=target_side, candidates=list(newest),
             from_stage=args.from_stage, activate=args.activate,
             note="dry-run; no writes")
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0

    # ---- Freeze ----------------------------------------------------------
    frozen = _freeze(account_id)
    if not (frozen.get("result") or {}).get("claimed"):
        step("abort", reason="freeze_failed", detail=frozen)
        print(json.dumps(report, indent=2, sort_keys=True))
        return 5
    step("freeze", ok=True, took_over=frozen.get("took_over"))
    # Let any in-flight probe/request finish and let the heartbeat drop the
    # old worker after it loses the ownership race.
    time.sleep(FREEZE_WAIT_SECONDS)

    journal = {"ts": ts, "installed": None, "backups": [], "retired": [],
               "target": target_side, "public_marker": False,
               "status_restore": None, "public_status_restore": None}
    stages = []
    stage_dir = tempfile.mkdtemp(prefix="p05-stage-")
    try:
        probes = []
        winner = None
        stage_host = None
        if args.from_stage:
            # Recovery path: a previous run's post-probe artifact (the probe
            # may already have rotated the session token, so the original
            # candidate file is stale).  Install that fresh artifact instead
            # of probing again and rotating a second time.
            stage_host = args.from_stage
            data = json.loads(Path(stage_host).read_text())
            identity = data.get("identity") or {}
            side = ("public" if str(stage_host).startswith(PUBLIC_ROOT)
                    else "commercial")
            winner = {
                "side": side, "candidate": "resume_stage", "staged": True,
                "account_id": identity.get("account_id"),
                "checkpoint_version": identity.get("version"),
                "session_sha12": combined_session_sha(
                    data.get("cookies") or {}),
            }
            step("resume", stage=stage_host, side=side)
        else:
            # ---- Scratch probes (post-probe state is copied to a host temp) --
            candidates = [("commercial", newest.get("commercial"),
                           "commercial_checkpoint"),
                          ("public", newest.get("public"), "public_checkpoint")]
            candidates.append(("commercial", None, "control_db_jar"))
            for side, row, label in candidates:
                if side not in newest and row is None:
                    continue
                data = probe_candidate(account_id, side, row, label,
                                       stage_dir=stage_dir)
                probes.append(data)
                if (winner is None
                        and data.get("identity_state") == "verified"
                        and data.get("account_id") == account_id
                        and data.get("stage_host")):
                    winner = data
        report["probes"] = probes
        if not args.from_stage:
            step("probe", candidates=len(probes),
                 verified=sum(1 for p in probes
                              if p.get("identity_state") == "verified"))

        if winner is None:
            step("abort", reason="no_verified_candidate")
            notes = _rollback(journal, account_id)
            report["rollback"] = notes
            shutil.rmtree(stage_dir, ignore_errors=True)
            print(json.dumps(report, indent=2, sort_keys=True))
            return 6

        report["winner"] = winner
        if not args.from_stage:
            stage_host = winner.get("stage_host")
            if not stage_host:
                raise RuntimeError("winner has no staged host file")
            stages.append(stage_host)
        step("winner", side=winner["side"], candidate=winner["candidate"],
             version=winner.get("checkpoint_version"),
             session_sha12=winner.get("session_sha12"))

        # ---- Install into the requested state root ------------------------
        # CheckpointJar keys on the credential version.  Historical candidates
        # carry their era's version; rebind to the current control version so
        # the target process actually loads the installed file.
        expected_version = None
        version_source = "control"
        if target_side == "public":
            public_version = _public_effective_version(account_id)
            expected_version = (int(public_version["version"])
                                if public_version.get("present")
                                and public_version.get("version") else None)
            version_source = "public"
        if not expected_version:
            expected_version = credential_version(account_id)
            version_source = "control"
        if not expected_version:
            raise RuntimeError("no credential version from either side")
        step("version", expected_version=expected_version,
             source=version_source)
        target = _install_from_stage(
            stage_host, target_root, account_id, expected_version,
            journal, ts)
        step("install", target=str(target),
             sha256=journal["installed"][1],
             rebound_from=journal.get("rebound_from"))

        # ---- Retire every other loadable checkpoint ----------------------
        retired = _retire_others(account_id, target, journal, ts)
        step("retire", count=len(retired), files=retired)

        # ---- Verify one loadable checkpoint before the production probe ---
        loadable = _loadable(account_id)
        if len(loadable) != 1 or Path(loadable[0]["path"]) != target:
            raise RuntimeError("post-install loadable count != 1")
        step("single_checkpoint", ok=True, count=1,
             path=loadable[0]["path"],
             sha12=loadable[0]["session_sha12"])

        # ---- Activation (paused accounts) ---------------------------------
        if args.activate:
            before = account.get("status")
            if before != "active":
                activated = _set_status(account_id, "active")
                journal["status_restore"] = before
                step("activate_control", **activated)
            if target_side == "public":
                try:
                    pub = _set_public_status(account_id, "active")
                    if pub.get("before") and pub["before"] != "active":
                        journal["public_status_restore"] = pub["before"]
                    step("activate_public", **pub)
                except Exception as exc:  # noqa: BLE001
                    step("activate_public", error=type(exc).__name__)

        # ---- Ownership: commercial claims; public gets a long owner marker -
        if target_side == "public":
            marked = _mark_public_owner(account_id)
            journal["public_marker"] = True
            step("public_owner", **marked)
        else:
            released = _release(account_id)
            step("release", **released)

        # The mirror keeps a short blocked cache from the 409 it got while
        # frozen; probing too early answers {"state": "absent"}.
        time.sleep(RELEASE_SETTLE_SECONDS)
        attempts = []
        probe = {}
        for attempt in range(PROBE_ATTEMPTS):
            probe = _production_probe(account_id, target_container)
            attempts.append(safe_probe(probe))
            if probe.get("identity_state") or probe.get("state") not in (None, "absent"):
                break
            if probe.get("error") and probe.get("state") is None:
                break
            if attempt + 1 < PROBE_ATTEMPTS:
                time.sleep(10)
        report["probe_attempts"] = attempts
        report["production_probe"] = safe_probe(probe)
        step("production_probe", **safe_probe(probe))
        if (probe.get("identity_state") != "verified"
                or probe.get("account_id") != account_id):
            step("rollback", reason="production_probe_failed")
            notes = _rollback(journal, account_id)
            report["rollback"] = notes
            if not journal.get("installed"):
                kept = _preserve_stage(stage_host, target_root, ts)
                if kept:
                    report["preserved_stage"] = kept
            _clean_stage(stages)
            shutil.rmtree(stage_dir, ignore_errors=True)
            print(json.dumps(report, indent=2, sort_keys=True))
            return 7

        # ---- Postconditions ----------------------------------------------
        owner_after = runtime_owner(account_id)
        live_owner = [row for row in owner_after
                      if int(row.get("lease_until") or 0) > int(time.time())]
        loadable_after = _loadable(account_id)
        step("postconditions", target_side=target_side,
             runtime_owners=owner_after,
             live_owner_count=len(live_owner),
             loadable_count=len(loadable_after),
             loadable_paths=[row["path"] for row in loadable_after])
        if len(live_owner) != 1 or len(loadable_after) != 1:
            step("rollback", reason="postcondition_failed")
            notes = _rollback(journal, account_id)
            report["rollback"] = notes
            _clean_stage(stages)
            shutil.rmtree(stage_dir, ignore_errors=True)
            print(json.dumps(report, indent=2, sort_keys=True))
            return 8

        _clean_stage(stages)
        shutil.rmtree(stage_dir, ignore_errors=True)
        report["result"] = "converged"
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    except Exception as exc:  # noqa: BLE001
        step("error", error=type(exc).__name__, detail=str(exc)[:300])
        notes = _rollback(journal, account_id)
        report["rollback"] = notes
        if not journal.get("installed"):
            kept = _preserve_stage(stage_host, target_root, ts)
            if kept:
                report["preserved_stage"] = kept
        _clean_stage(stages)
        shutil.rmtree(stage_dir, ignore_errors=True)
        print(json.dumps(report, indent=2, sort_keys=True))
        return 9


def run_verify(args):
    account_id = args.account
    files = _loadable(account_id)
    owner = runtime_owner(account_id)
    now = int(time.time())
    report = {
        "account_id": account_id,
        "loadable": files,
        "loadable_count": len(files),
        "runtime_owners": owner,
        "live_owner_count": sum(
            1 for row in owner if int(row.get("lease_until") or 0) > now),
    }
    if args.probe:
        container = (COMMERCIAL_CONTAINER if args.target == "commercial"
                     else PUBLIC_CONTAINER)
        report["production_probe"] = safe_probe(
            _production_probe(account_id, container))
    print(json.dumps(report, indent=2, sort_keys=True))
    ok = (len(files) == 1 and report["live_owner_count"] <= 1)
    return 0 if ok else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    inv = sub.add_parser("inventory", help="read-only checkpoint inventory")
    inv.add_argument("account", nargs="?")
    inv.add_argument("--json", action="store_true")
    inv.set_defaults(func=run_inventory)

    scr = sub.add_parser("scratch-probe", help="probe candidates in scratch")
    scr.add_argument("account")
    scr.add_argument("--candidate", choices=["both", "commercial", "public", "db"],
                     default="both")
    scr.add_argument("--file", help="probe one explicit host checkpoint path")
    scr.add_argument("--stage-dir",
                     help="host dir where verified post-probe states are saved")
    scr.set_defaults(func=run_scratch_probe)

    con = sub.add_parser("converge", help="freeze -> probe -> install -> retire")
    con.add_argument("account")
    con.add_argument("--apply", action="store_true")
    con.add_argument("--target", choices=["commercial", "public"],
                     default="commercial",
                     help="state root to install into (Plus/Pro commercial, "
                          "Free public)")
    con.add_argument("--activate", action="store_true",
                     help="set control status active after a verified install "
                          "(paused accounts)")
    con.add_argument(
        "--from-stage",
        help="recover by installing a verified post-probe artifact (e.g. a "
             "rolled-back .failed file) instead of probing again")
    con.set_defaults(func=run_converge)

    ver = sub.add_parser("verify", help="postcondition check")
    ver.add_argument("account")
    ver.add_argument("--probe", action="store_true")
    ver.add_argument("--target", choices=["commercial", "public"],
                     default="commercial")
    ver.set_defaults(func=run_verify)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
