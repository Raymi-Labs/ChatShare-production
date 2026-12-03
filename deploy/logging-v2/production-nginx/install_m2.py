#!/usr/bin/env python3
"""Install / roll back the M2 nginx change on ONE host. Never reloads nginx.

The reload is a separate, manual step inside the low-traffic window (see the
production plan). This tool only swaps files and runs `nginx -t`, and it
restores the originals by itself when `nginx -t` fails.

    install_m2.py check    --host ovh|entry            # live files == repo baseline?
    install_m2.py install  --host ovh|entry --backup-dir D
    install_m2.py rollback --host ovh|entry --backup-dir D
    install_m2.py verify   --host ovh|entry            # live files == patched?
    install_m2.py snapshot OUT                          # `nginx -T` to OUT (0600)
    install_m2.py diffsnap A B --host ovh|entry         # config files that changed between snapshots

Options for the throwaway drill: --root PREFIX (prefix for all target paths),
--manifest FILE (lines: <target path> <live sha256> <patched source path>),
--nginx-t "CMD" (the test command).

Run as root with `python3 -I`. Exit status: 0 ok, 1 refused or failed (state restored), 2 usage error.
"""
import argparse
import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
TARGETS = {
    "ovh": {"/etc/nginx/sites-enabled/chatshare-chat": "chatshare-chat",
            "/etc/nginx/sites-enabled/chatshare-chat-wildcard": "chatshare-chat-wildcard",
            "/etc/nginx/sites-enabled/chatshare-tv": "chatshare-tv"},
    "entry": {"/etc/nginx/sites-enabled/chatshare-edge": "chatshare-edge",
              "/etc/nginx/sites-enabled/chatshare-research": "chatshare-research"},
}


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def say(**kw):
    print(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **kw}), flush=True)


def manifest(a):
    """[(target real path, expected live sha256, patched source path)]"""
    rows = []
    if a.manifest:
        for line in Path(a.manifest).read_text().splitlines():
            if line.strip():
                t, s, p = line.split()
                rows.append((t, s, p))
        return rows
    for target, name in TARGETS[a.host].items():
        rows.append((a.root + target, sha(HERE / "live" / name), str(HERE / "patched" / name)))
    return rows


def real(path):
    # sites-enabled entries are symlinks on some hosts; write through to the real file.
    return os.path.realpath(path)


def nginx_t(a):
    r = subprocess.run(a.nginx_t, shell=True, capture_output=True, text=True)
    tail = (r.stderr or r.stdout).strip().splitlines()[-1:] or [""]
    return r.returncode == 0, tail[0][:200]


def write_like(dst, data, like):
    st = os.stat(like)
    tmp = dst + ".lv2-m2.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, st.st_mode & 0o7777)
    with contextlib.suppress(PermissionError):
        os.chown(tmp, st.st_uid, st.st_gid)
    os.replace(tmp, dst)


def cmd_check(a, rows):
    ok = True
    for target, want, _ in rows:
        have = sha(real(target))
        same = have == want
        ok &= same
        say(check=target, matches_repo_baseline=same, sha=have[:12])
    return ok


def cmd_install(a, rows):
    if not cmd_check(a, rows):
        say(refused="live files differ from the repo baseline; re-baseline first (someone else changed them)")
        return False
    good, msg = nginx_t(a)
    if not good:
        say(refused="nginx -t already fails before any change", detail=msg)
        return False
    d = Path(a.backup_dir)
    d.mkdir(mode=0o700, parents=True, exist_ok=False)
    index = []
    for target, _, _ in rows:
        r = real(target)
        b = d / (r.strip("/").replace("/", "__"))
        shutil.copy2(r, b)
        index.append({"target": target, "real": r, "backup": str(b), "sha": sha(b)})
    (d / "index.json").write_text(json.dumps(index, indent=2))
    say(backed_up=len(index), dir=str(d))
    for target, _, patched in rows:
        write_like(real(target), Path(patched).read_bytes(), real(target))
    good, msg = nginx_t(a)
    if good:
        say(installed=len(rows), nginx_t="ok", reload="NOT done; reload is a separate manual step")
        return True
    say(nginx_t="failed", detail=msg, action="restoring originals")
    restore(a, d)
    return False


def restore(a, d):
    index = json.loads((Path(d) / "index.json").read_text())
    ok = True
    for row in index:
        write_like(row["real"], Path(row["backup"]).read_bytes(), row["real"])
        same = sha(row["real"]) == row["sha"]
        ok &= same
        say(restored=row["target"], identical_to_backup=same)
    good, msg = nginx_t(a)
    say(nginx_t="ok" if good else "failed", detail=msg, reload="NOT done")
    return ok and good


def cmd_verify(a, rows):
    ok = True
    for target, _, patched in rows:
        same = sha(real(target)) == sha(patched)
        ok &= same
        say(verify=target, matches_patched=same)
    return ok


def cmd_snapshot(a):
    out = subprocess.run(["nginx", "-T"], capture_output=True, text=True)
    fd = os.open(a.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(out.stdout)
    say(snapshot=a.out, ok=out.returncode == 0)
    return out.returncode == 0


def split_files(text):
    files, cur = {}, None
    for line in text.splitlines():
        if line.startswith("# configuration file ") and line.endswith(":"):
            cur = line[len("# configuration file "):-1]
            files[cur] = []
        elif cur:
            files[cur].append(line)
    return {k: hashlib.sha256("\n".join(v).encode()).hexdigest() for k, v in files.items()}


def cmd_diffsnap(a, rows):
    before, after = split_files(Path(a.a).read_text()), split_files(Path(a.b).read_text())
    ours = {t for t, _, _ in rows} | {real(t) for t, _, _ in rows}
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    foreign = [k for k in changed if k not in ours]
    say(changed=changed, foreign_changes=foreign)
    return not foreign


def main():
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["check", "install", "rollback", "verify", "snapshot", "diffsnap"])
    p.add_argument("a", nargs="?")
    p.add_argument("b", nargs="?")
    p.add_argument("--host", choices=sorted(TARGETS))
    p.add_argument("--backup-dir")
    p.add_argument("--root", default="")
    p.add_argument("--manifest")
    p.add_argument("--nginx-t", default="nginx -t")
    a = p.parse_args()
    if a.action == "snapshot":
        a.out = a.a
        sys.exit(0 if cmd_snapshot(a) else 1)
    if not a.host and not a.manifest:
        sys.exit(2)
    rows = manifest(a)
    if a.action == "check":
        ok = cmd_check(a, rows)
    elif a.action == "install":
        if not a.backup_dir:
            sys.exit(2)
        ok = cmd_install(a, rows)
    elif a.action == "rollback":
        if not a.backup_dir:
            sys.exit(2)
        ok = restore(a, a.backup_dir)
    elif a.action == "verify":
        ok = cmd_verify(a, rows)
    else:
        ok = cmd_diffsnap(a, rows)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
