#!/usr/bin/env python3
"""Swap an ordered set of containers to new images, and roll them back, with proof.

Generalizes the two tools already used on OVH (the public mirror OOM-fix
``prod_swap.py`` and the commercial ``rollout.py``). Run on OVH as root.

    release_swap.py preview  PLAN.json (--drill | --stage production)
    release_swap.py apply    PLAN.json (--drill | --stage production) [--skip-drain]
    release_swap.py rollback PLAN.json (--drill | --stage production) [--skip-drain] [--force]
    release_swap.py verify   PLAN.json (--drill | --stage production)

PLAN.json::

    {"tag": "lv2-aa941709", "stage": "drill" | "production",
     "release_dir": "/opt/chatshare-ops-releases/<tag>/<site>",
     "services": [{"name": "...", "image": "repo:tag", "revision": "<40-hex>",
                   "health": {"port": 8899, "path": "/", "statuses": [401, 403], "host": ""}}],
     "drain": null
            | {"kind": "public-gate", "tool": ".../drain.py", "database": ".../public.sqlite3",
               "owner": "...", "start_below": 5, "max_wait": 900, "timeout": 900}
            | {"kind": "task-marker", "database": ".../mirror.sqlite3", "owner": "...", "timeout": 600},
     "cs_check": null
            | {"cmd": ["python3", "/opt/chatshare-commercial-releases/<tag>/tools/cs_check.py",
                       "--env", "production",
                       "--out", "/tmp/cs-evidence-<tag>"],
               "timeout": 120}}

What it guarantees:

* Clone-config swap: the new container gets the old container's exact Config,
  HostConfig, mounts and networks; only the image (and the image's own labels)
  change. Never ``docker compose up`` (renamed backups keep compose labels and
  compose would recreate them). The old container is kept, stopped, as
  ``<name>-before-<tag>``.
* Before anything changes, a normalized inspect of every old container is written
  to the 0700 release dir (env values are stored as hashes, never in clear).
* After each swap: image id and revision label are the expected ones; Env,
  HostConfig, mounts and network aliases are unchanged; the health probe passes.
  Any failure restores every container swapped so far, in reverse order.
* Rollback refuses unless the running containers are the ones this release
  created (someone may have redeployed since; ``--force`` overrides), restores in
  reverse order, and VERIFIES each restored container is running, healthy and
  normalized-inspect-equal (same container id) to the pre-deploy snapshot.

Guards: ``--drill`` requires every name to start with ``lv2drill-`` and every
release/drain path to live under ``/home/ubuntu/lv2drill/``; production needs
``--stage production`` and names from PRODUCTION_NAMES. Acceptance containers are
always refused (``swap_acceptance.py`` owns them). Any drain or release path that
contains ``production`` is refused unless the stage is production.
"""
import argparse
import copy
import hashlib
import http.client
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

DRILL_PREFIX = "lv2drill-"
DRILL_ROOT = "/home/ubuntu/lv2drill/"
PRODUCTION_NAMES = (
    "commercial-production-site", "commercial-production-control", "commercial-production-mirror",
    "commercial-production-browser-worker",
    "chatshare-public-production-site-1", "chatshare-public-production-site-recovered",
    "chatshare-public-production-mirror-1",
)
ACCEPTANCE_PREFIXES = ("commercial-acceptance-", "chatshare-public-benefit-", "chatshare-public-ingress")

# 2026-11-28: carpool.serve 被误部署到公益站事故——新容器用裸 docker run 创建，
# 跳过了 compose.yml，导致 CMD 指向了商业 app。
# preflight 在此拦截：检查新镜像 CMD 必须包含对应服务的入口点。
REQUIRED_CMD_FRAGMENT: dict[str, str] = {
    "chatshare-public-production-site-1": "carpool.public_web",
    "chatshare-public-production-site-recovered": "carpool.public_web",
}
PUBLIC_STATE_TARGETS = {
    "chatshare-public-production-site-1",
    "chatshare-public-production-site-recovered",
    "chatshare-public-production-mirror-1",
}
CONFIG_KEYS = ("Hostname", "Domainname", "User", "Env", "Cmd", "Entrypoint", "WorkingDir", "Labels",
               "ExposedPorts", "Volumes", "StopSignal", "StopTimeout", "Healthcheck", "Tty", "OpenStdin",
               "Image")
REVISION = "org.opencontainers.image.revision"
RUNTIME_ACTIONS_ENV = "CHATSHARE_MANAGEMENT_RUNTIME_ACTIONS"


def env_for(svc, env):
    if not svc.get("runtime_actions"):
        return env
    return [item for item in env if not item.startswith(RUNTIME_ACTIONS_ENV+"=")] + [
        RUNTIME_ACTIONS_ENV+"="+svc["runtime_actions"]]


def expected_identity(svc, before):
    if not svc.get("runtime_actions"):
        return before
    config = copy.deepcopy(before)
    # Other env values in the release record are already hashed.
    config["Config"]["Env"] = [
        item if not item.startswith(RUNTIME_ACTIONS_ENV+"=") else _hash_env(item)
        for item in env_for(svc, config["Config"]["Env"])
    ]
    return config


class Refused(SystemExit):
    def __init__(self, reason):
        super().__init__("refused: " + reason)
        self.reason = reason


def log(**kw):
    print(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **kw}), flush=True)


# --------------------------------------------------------------------------- docker
class _Unix(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(180)
        self.sock.connect("/var/run/docker.sock")


class Docker:
    """The few Docker Engine API calls this tool needs (API v1.45, unix socket)."""

    def _call(self, method, path, body=None, ok404=False):
        conn = _Unix("localhost", timeout=180)
        try:
            conn.request(method, "/v1.45" + path, json.dumps(body) if body is not None else None,
                         {"Content-Type": "application/json"})
            r = conn.getresponse()
            data = r.read()
            if ok404 and r.status == 404:
                return None
            if r.status >= 300 and r.status != 304:
                try:
                    msg = str(json.loads(data).get("message", ""))[:200]
                except ValueError:
                    msg = ""
                raise RuntimeError(f"docker_{r.status}:{path.split('?')[0]}:{msg}")
            return json.loads(data) if data else None
        finally:
            conn.close()

    def container(self, name):
        return self._call("GET", f"/containers/{urllib.parse.quote(name)}/json", ok404=True)

    def image(self, ref):
        return self._call("GET", f"/images/{urllib.parse.quote(ref, safe='')}/json", ok404=True)

    def stop(self, name, t):
        self._call("POST", f"/containers/{name}/stop?t={int(t)}")

    def rename(self, name, new):
        self._call("POST", f"/containers/{name}/rename?name={new}")

    def create(self, name, config):
        self._call("POST", f"/containers/create?name={name}", config)

    def start(self, name):
        self._call("POST", f"/containers/{name}/start")

    def probe(self, name, health):
        """HTTP GET inside the container's own network namespace; True if the status is accepted."""
        if health.get("kind") == "browser-worker":
            script = ("import os, pathlib,sys; "
                      "args=pathlib.Path('/proc/1/cmdline').read_bytes().split(b'\\0'); "
                      "cfg=pathlib.Path(os.environ.get('SLOT_WORKER_CONFIG','/run/private/worker.json')); "
                      "sys.exit(0 if b'/app/worker/browser_loop.py' in args and cfg.is_file() else 1)")
            return subprocess.run(["docker", "exec", name, "python", "-c", script],
                                  capture_output=True, timeout=30).returncode == 0
        host = health.get("host") or ""
        script = ("import sys,urllib.request,urllib.error\n"
                  f"r=urllib.request.Request('http://127.0.0.1:{int(health['port'])}{health.get('path', '/')}')\n"
                  + (f"r.add_header('Host',{host!r})\n" if host else "")
                  + "try: s=urllib.request.urlopen(r,timeout=5).status\n"
                  "except urllib.error.HTTPError as e: s=e.code\n"
                  f"sys.exit(0 if s in {list(health.get('statuses', [200]))!r} else 1)")
        return subprocess.run(["docker", "exec", name, "python", "-c", script],
                              capture_output=True, timeout=30).returncode == 0


# --------------------------------------------------------------------------- normalize
def _hash_env(entry):
    key, sep, value = entry.partition("=")
    return key + "=sha256:" + hashlib.sha256(value.encode()).hexdigest()[:16] if sep else entry


def normalize(c):
    """What must be identical for "same deployment": no IPs, no runtime state, no clear env values."""
    cfg = c.get("Config") or {}
    out_cfg = {k: copy.deepcopy(cfg.get(k)) for k in CONFIG_KEYS}
    out_cfg["Env"] = [_hash_env(e) for e in cfg.get("Env") or []]
    nets = ((c.get("NetworkSettings") or {}).get("Networks")) or {}
    own = {c.get("Id", ""), c.get("Id", "")[:12]}
    return {
        "Id": c.get("Id"),
        "Name": (c.get("Name") or "").lstrip("/"),
        "Image": c.get("Image"),
        "Config": out_cfg,
        "HostConfig": copy.deepcopy(c.get("HostConfig")),
        "Mounts": sorted(({k: m.get(k) for k in ("Type", "Source", "Destination", "Mode", "RW", "Propagation")}
                          for m in c.get("Mounts") or []), key=lambda m: (m["Destination"] or "", m["Source"] or "")),
        "Networks": {n: sorted(a for a in (i.get("Aliases") or []) if a not in own) for n, i in sorted(nets.items())},
    }


def identity_diff(new, old, image_labels):
    """Fields that differ between a fresh clone and its original, beyond image and image labels.

    In a joined network namespace (NetworkMode container:...) Docker does not accept
    Hostname/ExposedPorts and fills them in itself (owner's hostname, the image's EXPOSE),
    so those two are not compared there."""
    a, b = copy.deepcopy(new), copy.deepcopy(old)
    for n in (a, b):
        n.pop("Id"), n.pop("Image"), n["Config"].pop("Image")
        if str((n.get("HostConfig") or {}).get("NetworkMode", "")).startswith("container:"):
            n["Config"].pop("Hostname", None), n["Config"].pop("Domainname", None), n["Config"].pop("ExposedPorts", None)
    expected_labels = {**(b["Config"].pop("Labels") or {}), **(image_labels or {})}
    labels = a["Config"].pop("Labels") or {}
    diffs = [k for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)]
    diffs += ["Config." + k for k in sorted(set(a["Config"]) | set(b["Config"])) if a["Config"].get(k) != b["Config"].get(k)]
    diffs = [d for d in diffs if d != "Config"]
    if labels != expected_labels:
        diffs.append("Config.Labels")
    return diffs


def full_diff(a, b):
    keys = sorted(set(a) | set(b))
    out = [k for k in keys if k != "Config" and a.get(k) != b.get(k)]
    ca, cb = a.get("Config") or {}, b.get("Config") or {}
    out += ["Config." + k for k in sorted(set(ca) | set(cb)) if ca.get(k) != cb.get(k)]
    return out


# --------------------------------------------------------------------------- guards
def check_plan(plan, drill, stage):
    want = "drill" if drill else stage
    if want not in ("drill", "production"):
        raise Refused("pass --drill or --stage production")
    if plan.get("stage") != want:
        raise Refused(f"plan stage {plan.get('stage')!r} does not match command line {want!r}")
    tag = plan.get("tag", "")
    if not tag or any(ch in tag for ch in "/ \t") or len(tag) > 80:
        raise Refused("bad tag")
    services = plan.get("services") or []
    if not services:
        raise Refused("no services")
    names = [s["name"] for s in services]
    if len(set(names)) != len(names):
        raise Refused("duplicate service")
    for s in services:
        n = s["name"]
        if n.startswith(ACCEPTANCE_PREFIXES):
            raise Refused(f"{n} is an acceptance container (use swap_acceptance.py)")
        if drill and not n.startswith(DRILL_PREFIX):
            raise Refused(f"--drill only swaps {DRILL_PREFIX}* containers, not {n}")
        if not drill and n not in PRODUCTION_NAMES:
            raise Refused(f"{n} is not an allowed production container")
        if len(s.get("revision", "")) != 40:
            raise Refused(f"{n}: revision must be the full 40-hex commit")
        h = s.get("health") or {}
        if s.get("runtime_actions") and (n != "commercial-production-control"
                                         or s["runtime_actions"] not in ("browser,slots_create", "browser,slots_create,staged_import")):
            raise Refused(f"{n}: invalid runtime_actions")
        if h.get("kind") == "browser-worker":
            if n != "commercial-production-browser-worker":
                raise Refused(f"{n}: browser-worker check scoped to browser worker")
        elif not isinstance(h.get("port"), int):
            raise Refused(f"{n}: health.port required")
    if not plan.get("release_dir"):
        raise Refused("release_dir required")
    # Paths this tool writes or that the drain step writes into (the drain marker sits
    # next to the database). The drain program itself may live anywhere.
    written = [plan["release_dir"]]
    drain = plan.get("drain")
    if drain:
        if drain.get("kind") not in ("public-gate", "task-marker"):
            raise Refused("unknown drain kind")
        if not drain.get("database") or not drain.get("owner"):
            raise Refused("drain needs database and owner")
        if drain["kind"] == "public-gate" and not drain.get("tool"):
            raise Refused("public-gate drain needs tool")
        written.append(drain["database"])
    for p in written:
        real = os.path.realpath(p) if os.path.exists(p) else os.path.normpath(p)
        for candidate in {p, real}:
            if "production" in candidate and want != "production":
                raise Refused(f"path {p} contains 'production' but stage is {want}")
            if drill and not (os.path.normpath(candidate) + "/").startswith(DRILL_ROOT):
                raise Refused(f"--drill paths must live under {DRILL_ROOT}: {p}")
    return services


# --------------------------------------------------------------------------- drain
class Drain:
    def __init__(self, spec, skip=False, sleep=time.sleep, run=subprocess.run):
        self.spec, self.skip, self.sleep, self.run = spec, skip or not spec, sleep, run
        self.active = False

    def _gate(self, action):
        s = self.spec
        out = self.run(["python3", "-I", s["tool"], action, "--database", s["database"], "--owner", s["owner"]],
                       capture_output=True, text=True)
        if out.returncode:
            raise RuntimeError("drain_" + action + "_failed")
        return json.loads(out.stdout)

    def _marker(self):
        return Path(self.spec["database"]).with_name("deployment-drain.json")

    def _running(self):
        db = self.spec["database"]
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10) as c:
            return c.execute("SELECT count(*) FROM pb_tasks WHERE state='running'").fetchone()[0]

    def begin(self):
        if self.skip:
            return
        s = self.spec
        timeout = s.get("timeout", 900)
        if s["kind"] == "public-gate":
            deadline = time.monotonic() + s.get("max_wait", 900)
            while self._gate("status")["running_tasks"] > s.get("start_below", 5):
                if time.monotonic() >= deadline:
                    raise RuntimeError("no_quiet_moment")
                self.sleep(5)
            self._gate("begin")
            self.active = True
            deadline = time.monotonic() + timeout
            while self._gate("status")["running_tasks"]:
                if time.monotonic() >= deadline:
                    raise RuntimeError("drain_timeout")
                self.sleep(3)
            self._gate("seal")
        else:
            marker = self._marker()
            if marker.exists():
                raise RuntimeError("another_release_draining")
            with marker.open("x") as f:
                json.dump({"phase": "draining", "owner": s["owner"]}, f)
            self.active = True
            deadline = time.monotonic() + timeout
            while self._running():
                if time.monotonic() >= deadline:
                    raise RuntimeError("drain_timeout_no_force")
                self.sleep(10)
            marker.write_text(json.dumps({"phase": "sealed", "owner": s["owner"]}))
        log(drained=True, kind=s["kind"])

    def end(self):
        if self.skip or not self.active:
            return
        s = self.spec
        if s["kind"] == "public-gate":
            self._gate("resume")
        else:
            marker = self._marker()
            if marker.exists() and json.loads(marker.read_text()).get("owner") == s["owner"]:
                marker.unlink()
        self.active = False
        log(gate="reopened", kind=s["kind"])


# --------------------------------------------------------------------------- core
class Release:
    def __init__(self, plan, docker, drain, sleep=time.sleep):
        self.plan, self.d, self.drain, self.sleep = plan, docker, drain, sleep
        self.tag = plan["tag"]
        self.dir = Path(plan["release_dir"])

    def backup_name(self, name):
        return f"{name}-before-{self.tag}"

    def failed_name(self, name):
        return f"{name}-failed-{self.tag}"

    def _state(self):
        p = self.dir / "state.json"
        return json.loads(p.read_text()) if p.exists() else None

    def _write(self, name, data):
        p = self.dir / name
        tmp = p.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1, sort_keys=True)
        os.replace(tmp, p)

    def _wait_running(self, name, tries=30):
        for _ in range(tries):
            c = self.d.container(name)
            if c and c["State"]["Running"]:
                return c
            self.sleep(1)
        c = self.d.container(name)
        if not (c and c["State"]["Running"]):
            raise RuntimeError(f"not_running:{name}")
        return c

    def _healthy(self, svc):
        h = svc["health"]
        for _ in range(int(h.get("tries", 40))):
            if self.d.probe(svc["name"], h):
                return True
            self.sleep(2)
        return False

    def preflight(self):
        rows = []
        for svc in self.plan["services"]:
            n = svc["name"]
            old = self.d.container(n)
            img = self.d.image(svc["image"])
            if not old or not old["State"]["Running"]:
                raise Refused(f"{n} is not running")
            if not img:
                raise Refused(f"image {svc['image']} not found")
            rev = (img["Config"].get("Labels") or {}).get(REVISION)
            if rev != svc["revision"]:
                raise Refused(f"{svc['image']} revision {str(rev)[:8]} != {svc['revision'][:8]}")
            if old["Image"] == img["Id"]:
                raise Refused(f"{n} already runs {svc['image']}")
            for other in (self.backup_name(n), self.failed_name(n)):
                if self.d.container(other):
                    raise Refused(f"{other} already exists")
            # 2026-11-27: business.sqlite3 丢失事故（account-health-7bf9b0bd 用裸 docker run
            # 重建 site 容器，没继承 /state mount，导致 528 个用户数据不可见）。
            # 如果旧容器有 /state mount 而且是 host bind，说明业务数据在宿主机持久化——
            # release_swap.py 会正确继承它；但如果 /state 没有外部 mount（ephemeral），
            # 则重建后容器用镜像内空库，业务数据丢失。在这里明确拒绝 ephemeral /state。
            state_paths = {"/state"}
            if n in PUBLIC_STATE_TARGETS:
                state_paths.add("/public-state")
            state_mounts = [m for m in (old.get("Mounts") or [])
                            if m.get("Destination") in state_paths and m.get("Type") == "bind"]
            if not state_mounts:
                raise Refused(
                    f"{n} has no bind mount for {' or '.join(sorted(state_paths))}."
                )
            # 2026-11-28: carpool.serve 被误部署到公益站——新容器跳过 compose.yml 直接
            # docker run，CMD 指向了商业 app。检查新镜像 CMD 必须包含预期的入口点，
            # 把这类错误拦在 preflight 阶段，让 Agent 收到明确报错而不是悄悄上错代码。
            required_cmd = REQUIRED_CMD_FRAGMENT.get(n)
            if n == "commercial-production-site":
                old_cmd = (old.get("Config") or {}).get("Cmd") or []
                required_cmd = next((entry for entry in ("chatshare_site", "carpool.serve")
                                     if entry in old_cmd), None)
                if required_cmd is None:
                    raise Refused(f"{n}: unsupported current application command")
            if required_cmd:
                img_cmd = " ".join(img["Config"].get("Cmd") or [])
                if required_cmd not in img_cmd:
                    raise Refused(
                        f"{n}: image CMD {img_cmd!r} does not contain {required_cmd!r}. "
                        f"Wrong image for this container — build from the correct source "
                        f"(expected entrypoint: {required_cmd})."
                    )
            rows.append((svc, old, img))
        return rows

    def preview(self):
        rows = self.preflight()
        for svc, old, img in rows:
            log(plan="swap", name=svc["name"], old_image=old["Config"]["Image"], old_id=old["Image"][7:19],
                new_image=svc["image"], new_id=img["Id"][7:19], revision=svc["revision"][:8],
                mounts=[m["Destination"] for m in old["Mounts"]],
                networks=sorted(((old.get("NetworkSettings") or {}).get("Networks")) or {}),
                network_mode=old["HostConfig"].get("NetworkMode"))
        log(preview=True, release_dir=str(self.dir), drain=(self.plan.get("drain") or {}).get("kind"))
        return rows

    def _clone_config(self, old, svc, img):
        config = copy.deepcopy(old["Config"])
        config["Image"] = svc["image"]
        config["Env"] = env_for(svc, config.get("Env") or [])
        config["Labels"] = {**(config.get("Labels") or {}), **(img["Config"].get("Labels") or {})}
        config["HostConfig"] = copy.deepcopy(old["HostConfig"])
        nets = ((old.get("NetworkSettings") or {}).get("Networks")) or {}
        mode = old["HostConfig"].get("NetworkMode") or ""
        if mode.startswith("container:"):
            # Docker refuses an explicit hostname or exposed ports in a joined network
            # namespace ("conflicting options"); it inherits both from the namespace owner,
            # which is what the old container had, so leave them unset.
            for key in ("Hostname", "Domainname", "ExposedPorts"):
                config.pop(key, None)
        if nets and not mode.startswith("container:"):
            config["NetworkingConfig"] = {"EndpointsConfig": {
                net: {"Aliases": [a for a in (info.get("Aliases") or []) if a not in (old["Id"], old["Id"][:12])]}
                for net, info in nets.items()}}
        return config

    def _restore(self, name, previous, expect=None):
        """Put the backup back under `name` and prove it is the same, running, container."""
        cur = self.d.container(name)
        if cur:
            if cur["State"]["Running"]:
                self.d.stop(name, 120)
            self.d.rename(name, self.failed_name(name))
        self.d.rename(previous, name)
        self.d.start(name)
        restored = self._wait_running(name)
        if expect is not None:
            diff = full_diff(normalize(restored), expect)
            if diff:
                raise RuntimeError(f"restored_differs:{name}:{','.join(diff)}")
        return restored

    def apply(self):
        rows = self.preflight()
        self.dir.mkdir(parents=True, exist_ok=False, mode=0o700)
        os.chmod(self.dir, 0o700)
        before = {svc["name"]: normalize(old) for svc, old, _ in rows}
        self._write("before.json", before)
        state = {"tag": self.tag, "phase": "applying", "swapped": [], "started": time.time()}
        self._write("state.json", state)
        t0 = time.monotonic()
        try:
            self.drain.begin()
            for svc, old, img in rows:
                n, previous = svc["name"], self.backup_name(svc["name"])
                config = self._clone_config(old, svc, img)
                state["swapped"].append({"name": n, "old_id": old["Id"], "previous": previous,
                                         "renamed": False, "new_id": None})
                self._write("state.json", state)
                self.d.stop(n, 120)
                self.d.rename(n, previous)
                state["swapped"][-1]["renamed"] = True
                self._write("state.json", state)
                self.d.create(n, config)
                self.d.start(n)
                cur = self._wait_running(n)
                state["swapped"][-1]["new_id"] = cur["Id"]
                self._write("state.json", state)
                if cur["Image"] != img["Id"]:
                    raise RuntimeError(f"image_mismatch:{n}")
                if (cur["Config"].get("Labels") or {}).get(REVISION) != svc["revision"]:
                    raise RuntimeError(f"revision_mismatch:{n}")
                diff = identity_diff(normalize(cur), expected_identity(svc, before[n]), img["Config"].get("Labels"))
                if diff:
                    raise RuntimeError(f"identity_changed:{n}:{','.join(diff)}")
                if not self._healthy(svc):
                    raise RuntimeError(f"health_check_failed:{n}")
                log(swapped=n, kept=previous, revision=svc["revision"][:8], image=svc["image"])
            cs_check = self.plan.get("cs_check")
            if cs_check:
                result = subprocess.run(cs_check["cmd"], capture_output=True, text=True,
                                        timeout=cs_check.get("timeout", 120))
                log(cs_check=True, exit=result.returncode,
                    out=result.stdout.strip()[-400:] if result.stdout else "")
                if result.returncode != 0:
                    raise RuntimeError(f"cs_check_failed:exit={result.returncode}")
            state["phase"] = "applied"
            state["apply_seconds"] = round(time.monotonic() - t0, 1)
            self._write("state.json", state)
            log(applied=True, seconds=state["apply_seconds"], release_dir=str(self.dir))
            return state
        except BaseException as exc:
            log(error=type(exc).__name__, detail=str(exc)[:160])
            for row in reversed(state["swapped"]):
                n = row["name"]
                try:
                    if row["renamed"]:
                        self._restore(n, row["previous"], before[n])
                    else:  # stopped (maybe) but never renamed: just start the original again
                        self.d.start(n)
                        restored = self._wait_running(n)
                        if full_diff(normalize(restored), before[n]):
                            raise RuntimeError(f"restored_differs:{n}")
                    log(restored=n)
                except Exception as e2:  # keep going; report loudly
                    log(restore_failed=n, detail=str(e2)[:160])
            state["phase"] = "apply_failed_restored" if state["swapped"] else "aborted_unchanged"
            self._write("state.json", state)
            raise
        finally:
            self.drain.end()

    def rollback(self, force=False):
        state = self._state()
        if not state:
            raise Refused(f"no release record in {self.dir}")
        if state["phase"] == "rolled_back":
            raise Refused("already rolled back")
        if state["phase"] in ("apply_failed_restored", "aborted_unchanged"):
            raise Refused(f"apply ended as {state['phase']}; the originals are running, nothing to roll back")
        before = json.loads((self.dir / "before.json").read_text())
        swapped = {r["name"]: r for r in state["swapped"] if r.get("renamed", True)}
        todo = []
        for svc in reversed(self.plan["services"]):
            n = svc["name"]
            row = swapped.get(n)
            if not row:
                continue
            prev = self.d.container(row["previous"])
            if not prev:
                raise Refused(f"backup {row['previous']} is missing")
            if prev["Id"] != row["old_id"]:
                raise Refused(f"backup {row['previous']} is not the container this release kept")
            cur = self.d.container(n)
            if cur and row["new_id"] and cur["Id"] != row["new_id"] and not force:
                raise Refused(f"{n} is no longer the container this release created (redeployed since?); "
                              "use --force only if you mean to discard that deployment")
            todo.append((n, row))
        if not todo:
            raise Refused("nothing to roll back")
        t0 = time.monotonic()
        self.drain.begin()
        results = []
        try:
            for n, row in todo:
                svc = next(s for s in self.plan["services"] if s["name"] == n)
                self._restore(n, row["previous"], before[n])
                healthy = self._healthy(svc)
                if not healthy:
                    raise RuntimeError(f"restored_unhealthy:{n}")
                results.append({"name": n, "same_container": True, "healthy": healthy})
                log(rolled_back=n, kept_failed=self.failed_name(n))
        finally:
            self.drain.end()
        state["phase"] = "rolled_back"
        state["rollback_seconds"] = round(time.monotonic() - t0, 1)
        self._write("state.json", state)
        log(rolled_back=True, seconds=state["rollback_seconds"], services=[r["name"] for r in results])
        return state

    def verify(self):
        state = self._state()
        before = json.loads((self.dir / "before.json").read_text()) if state else {}
        out = []
        for svc in self.plan["services"]:
            n = svc["name"]
            cur = self.d.container(n)
            row = {"name": n, "running": bool(cur and cur["State"]["Running"])}
            if cur and state and state["phase"] == "applied":
                img = self.d.image(svc["image"])
                row["revision_ok"] = (cur["Config"].get("Labels") or {}).get(REVISION) == svc["revision"]
                row["identity_diff"] = identity_diff(normalize(cur), expected_identity(svc, before[n]), img["Config"].get("Labels"))
            elif cur and state:
                row["diff_vs_snapshot"] = full_diff(normalize(cur), before[n])
            row["healthy"] = bool(cur) and self._healthy({**svc, "health": {**svc["health"], "tries": 3}})
            out.append(row)
        log(verify=out, phase=(state or {}).get("phase"))
        ok = all(r["running"] and r["healthy"] and not r.get("identity_diff") and not r.get("diff_vs_snapshot")
                 and r.get("revision_ok", True) for r in out)
        return ok, out


def main(argv=None, docker=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("action", choices=["preview", "apply", "rollback", "verify"])
    p.add_argument("plan")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--drill", action="store_true")
    g.add_argument("--stage", choices=["production"])
    p.add_argument("--skip-drain", action="store_true", help="emergency only: do not wait for running tasks")
    p.add_argument("--force", action="store_true", help="rollback even if the running container is not ours")
    a = p.parse_args(argv)
    plan = json.loads(Path(a.plan).read_text())
    check_plan(plan, a.drill, a.stage)
    rel = Release(plan, docker or Docker(), Drain(plan.get("drain"), skip=a.skip_drain))
    if a.action == "preview":
        rel.preview()
    elif a.action == "apply":
        rel.apply()
    elif a.action == "rollback":
        rel.rollback(force=a.force)
    else:
        ok, _ = rel.verify()
        if not ok:
            sys.exit(2)


if __name__ == "__main__":
    main()
