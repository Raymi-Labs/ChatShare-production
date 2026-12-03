#!/usr/bin/env python3
"""Swap ONE acceptance container to a new image, keeping env/mounts/network.

Run on OVH as root. Refuses any container whose name does not start with an
acceptance prefix. Keeps the old container renamed ``<name>-before-<tag>``
(stopped) for rollback; on failure restores it.

    swap_acceptance.py NAME IMAGE TAG [--add-env KEY=VALUE ...] [--apply]
    swap_acceptance.py NAME --rollback TAG

Rollback refuses unless ``<name>-before-<tag>`` exists, and afterwards VERIFIES
that the restored container is running, is the very container that was kept
(same id) and runs the pre-swap image; otherwise it exits non-zero and says so.
It also refuses when the current ``<name>`` was not created by this tag (label
``chatshare.swap.tag``; containers created before this label existed carry none),
unless ``--force``: rolling back would otherwise take down a newer deployment.
"""
import argparse
import copy
import http.client
import json
import socket
import subprocess
import sys
import time

ALLOWED = ("commercial-acceptance-", "chatshare-public-benefit-")
TAG_LABEL = "chatshare.swap.tag"  # stamped on containers this tool creates; rollback checks it


class Docker(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(120)
        self.sock.connect("/var/run/docker.sock")


def call(method, path, body=None):
    conn = Docker("localhost", timeout=120)
    try:
        conn.request(method, "/v1.45" + path, json.dumps(body) if body is not None else None,
                     {"Content-Type": "application/json"})
        r = conn.getresponse()
        data = r.read()
        if r.status >= 300:
            raise RuntimeError(f"docker_{r.status}")
        return json.loads(data) if data else None
    finally:
        conn.close()


def inspect(target):
    return json.loads(subprocess.check_output(["docker", "inspect", target]))[0]


def exists(target):
    return subprocess.run(["docker", "inspect", target], capture_output=True).returncode == 0


def same_mounts(before, after):
    # Docker does not preserve inspection order across container recreation.
    return sorted(before, key=lambda m: m["Destination"]) == sorted(after, key=lambda m: m["Destination"])


def rollback(name, tag, force=False, wait=30, sleep=time.sleep):
    """Put <name>-before-<tag> back as <name>; prove it runs the pre-swap image."""
    previous = f"{name}-before-{tag}"
    if not exists(previous):
        sys.exit(f"refused: {previous} does not exist")
    kept = inspect(previous)
    if exists(name):
        cur = inspect(name)
        stamped = (cur["Config"].get("Labels") or {}).get(TAG_LABEL)
        if stamped != tag and not force:
            sys.exit(f"refused: {name} was not deployed by tag {tag} (label {TAG_LABEL}={stamped!r}); "
                     "someone redeployed since, and rolling back would take that deployment down. "
                     "--force only if you mean that")
        call("POST", f"/containers/{name}/stop?t=30")
        call("POST", f"/containers/{name}/rename?name={name}-failed-{tag}")
    call("POST", f"/containers/{previous}/rename?name={name}")
    call("POST", f"/containers/{name}/start")
    restored = None
    for _ in range(wait):
        restored = inspect(name)
        if restored["State"]["Running"]:
            break
        sleep(1)
    sleep(3)
    restored = inspect(name)
    problems = []
    if not restored["State"]["Running"]:
        problems.append("not_running")
    if restored["Id"] != kept["Id"]:
        problems.append("different_container")
    if restored["Image"] != kept["Image"]:
        problems.append("different_image")
    result = {"rolled_back": name, "restored_from": previous, "running": restored["State"]["Running"],
              "image": restored["Config"].get("Image"), "image_id": restored["Image"][7:19],
              "restarts": restored.get("RestartCount"), "ok": not problems, "problems": problems}
    print(json.dumps(result), flush=True)
    if problems:
        sys.exit("rollback_verification_failed: " + ",".join(problems))
    return result


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("name")
    p.add_argument("image", nargs="?")
    p.add_argument("tag")
    p.add_argument("--add-env", action="append", default=[])
    p.add_argument("--log-rotate", action="store_true",
                   help="set json-file max-size=10m max-file=3 (same image allowed)")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--rollback", action="store_true")
    p.add_argument("--force", action="store_true",
                   help="rollback even if NAME no longer runs the image this tag deployed")
    a = p.parse_args(argv)
    if not a.name.startswith(ALLOWED) or "production" in a.name:
        sys.exit("refused: not an acceptance container")
    previous = f"{a.name}-before-{a.tag}"
    if a.rollback:
        rollback(a.name, a.tag, force=a.force)
        return
    old = inspect(a.name)
    image = inspect(a.image)
    assert old["State"]["Running"], "old_not_running"
    assert old["Image"] != image["Id"] or a.log_rotate, "already_deployed"
    config = copy.deepcopy(old["Config"])
    config["Image"] = a.image
    config["Labels"] = {**(config.get("Labels") or {}), **(image["Config"].get("Labels") or {}), TAG_LABEL: a.tag}
    env = [e for e in config.get("Env") or [] if not any(e.startswith(k.split("=", 1)[0] + "=") for k in a.add_env)]
    config["Env"] = env + list(a.add_env)
    config["HostConfig"] = copy.deepcopy(old["HostConfig"])
    if a.log_rotate:
        config["HostConfig"]["LogConfig"] = {"Type": "json-file", "Config": {"max-size": "10m", "max-file": "3"}}
    config["NetworkingConfig"] = {"EndpointsConfig": {
        net: {"Aliases": [x for x in (info.get("Aliases") or []) if x not in (old["Id"], old["Id"][:12])]}
        for net, info in old["NetworkSettings"]["Networks"].items()}}
    plan = {"name": a.name, "old_image": old["Image"][7:19], "new_image": image["Id"][7:19],
            "added_env_keys": [k.split("=", 1)[0] for k in a.add_env], "mounts": [m["Source"] for m in old["Mounts"]],
            "log_config": config["HostConfig"]["LogConfig"],
            "mode": "apply" if a.apply else "preview"}
    print(json.dumps(plan), flush=True)
    if not a.apply:
        return
    renamed = created = False
    try:
        call("POST", f"/containers/{a.name}/stop?t=60")
        call("POST", f"/containers/{a.name}/rename?name={previous}")
        renamed = True
        call("POST", f"/containers/create?name={a.name}", config)
        created = True
        call("POST", f"/containers/{a.name}/start")
        cur = inspect(a.name)
        assert cur["Image"] == image["Id"]
        assert same_mounts(cur["Mounts"], old["Mounts"])
        expected = copy.deepcopy(old["HostConfig"])
        if a.log_rotate:
            expected["LogConfig"] = config["HostConfig"]["LogConfig"]
        assert cur["HostConfig"] == expected
        extra = set(cur["Config"]["Env"]) - set(old["Config"]["Env"])
        assert {e.split("=", 1)[0] for e in extra} <= {k.split("=", 1)[0] for k in a.add_env}
        for _ in range(30):
            if inspect(a.name)["State"]["Running"]:
                break
            time.sleep(1)
        time.sleep(3)
        assert inspect(a.name)["State"]["Running"], "new_container_not_running"
        print(json.dumps({"status": "swapped", "name": a.name, "kept": previous}), flush=True)
    except BaseException:
        if created:
            try:
                call("POST", f"/containers/{a.name}/stop?t=10")
                call("POST", f"/containers/{a.name}/rename?name={a.name}-failed-{a.tag}")
            except Exception:
                pass
        if renamed:
            call("POST", f"/containers/{previous}/rename?name={a.name}")
            call("POST", f"/containers/{a.name}/start")
        print(json.dumps({"status": "failed_restored", "name": a.name}), flush=True)
        raise


if __name__ == "__main__":
    main()
