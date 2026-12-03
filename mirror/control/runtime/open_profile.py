"""Local Chrome profile opener — ADSPower-style, via SSHFS.

Usage:
    python3 open_profile.py <account_id> --ssh-host <host> [--worker-config <path>]

Mounts the account's Chrome profiles directory from the server over SSHFS and
launches local Chrome against it.  Cookie values are never read, printed, or
logged by this script.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path

WORKER_CONFIG_DEFAULT = "/run/private/worker.json"
PROFILES_DIR_PATTERN = "/var/lib/chatshare-linux-chrome/{slot_id}/profiles"


def load_worker_config(path: str | None = None) -> dict:
    """Load worker.json from *path*, $WORKER_CONFIG, or the default location."""
    cfg_path = path or os.environ.get("WORKER_CONFIG", WORKER_CONFIG_DEFAULT)
    with open(cfg_path) as fh:
        return json.load(fh)


def find_slot_for_account(db_path: str, account_id: str) -> str:
    """Return the slot_id for *account_id* from the state DB (read-only)."""
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT slot_id FROM accounts WHERE account_id = ?", (account_id,)
        ).fetchone()
    if row is None:
        raise ValueError(f"account not found: {account_id}")
    slot_id = row["slot_id"]
    if not slot_id:
        raise ValueError(f"account {account_id} has no assigned slot")
    return slot_id


def profiles_dir_for_slot(slot_id: str) -> str:
    return PROFILES_DIR_PATTERN.format(slot_id=slot_id)


def find_local_chrome() -> str:
    """Return path to local Chrome or Chromium, preferring Chrome on macOS."""
    candidates = []
    if platform.system() == "Darwin":
        candidates += [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
    candidates += ["google-chrome", "chromium", "chromium-browser"]
    for c in candidates:
        if Path(c).is_file() or shutil.which(c):
            return c
    raise FileNotFoundError(
        "No local Chrome or Chromium found. Install Google Chrome and retry."
    )


def build_sshfs_command(ssh_host: str, remote_path: str, local_mount: str) -> list[str]:
    return ["sshfs", f"{ssh_host}:{remote_path}", local_mount, "-o", "reconnect"]


def unmount(local_mount: str) -> None:
    """Unmount *local_mount*; tries diskutil (macOS) then fusermount (Linux)."""
    if platform.system() == "Darwin":
        subprocess.run(["diskutil", "unmount", local_mount], check=False)
    else:
        subprocess.run(["fusermount", "-u", local_mount], check=False)


def open_profile(
    account_id: str,
    ssh_host: str,
    worker_config_path: str | None = None,
) -> None:
    """Mount the account's Chrome profile over SSHFS and open local Chrome."""
    cfg = load_worker_config(worker_config_path)
    db_path = cfg["db"]
    slot_id = find_slot_for_account(db_path, account_id)
    remote_profiles_dir = profiles_dir_for_slot(slot_id)
    chrome_bin = find_local_chrome()

    with tempfile.TemporaryDirectory(prefix="chatshare-profile-") as local_mount:
        print(
            f"Mounting {ssh_host}:{remote_profiles_dir} → {local_mount}",
            flush=True,
        )
        sshfs_cmd = build_sshfs_command(ssh_host, remote_profiles_dir, local_mount)
        subprocess.run(sshfs_cmd, check=True)
        try:
            user_data_dir = str(Path(local_mount) / slot_id)
            chrome_args = [
                chrome_bin,
                f"--user-data-dir={user_data_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-sync",
            ]
            print(f"Opening Chrome for account {account_id} (slot {slot_id})", flush=True)
            proc = subprocess.Popen(chrome_args)
            try:
                input("Chrome is open. Press Enter to close and unmount…\n")
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
        finally:
            print("Unmounting…", flush=True)
            unmount(local_mount)
            print("Done.", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Open the local Chrome window for a ChatShare account via SSHFS. "
            "Useful for re-logging in after session_dead."
        )
    )
    parser.add_argument("account_id", help="Account ID to open")
    parser.add_argument(
        "--ssh-host",
        required=True,
        help="SSH host alias (from ~/.ssh/config) or user@host",
    )
    parser.add_argument(
        "--worker-config",
        default=None,
        metavar="PATH",
        help=(
            f"Path to worker.json "
            f"(default: $WORKER_CONFIG or {WORKER_CONFIG_DEFAULT})"
        ),
    )
    args = parser.parse_args()
    open_profile(
        account_id=args.account_id,
        ssh_host=args.ssh_host,
        worker_config_path=args.worker_config,
    )


if __name__ == "__main__":
    main()
