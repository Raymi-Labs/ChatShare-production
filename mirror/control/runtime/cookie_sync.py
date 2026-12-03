"""Periodic Chrome -> checkpoint cookie sync.

Reads live cookies from a managed Chrome via CDP and writes them to
the same on-disk format used by CheckpointJar, without touching
account state or the database.
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import time
from pathlib import Path

try:
    from .capture import capture  # package-style import
except ImportError:  # pragma: no cover - flat runtime layout (service.py style)
    from capture import capture

log = logging.getLogger("mirror.control.runtime.cookie_sync")

MIN_REFRESH_GAP = 3600       # skip if checkpoint mtime < 1 hour ago
SYNC_INTERVAL = 6 * 3600    # full-sweep cadence


def _checkpoint_path(state_dir: str, account_id: str, version, origin: str) -> Path:
    identity = {"account_id": account_id, "version": version, "origin": origin}
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return Path(state_dir) / "cookie-checkpoints" / (key + ".json")


async def sync_one(
    account_id: str,
    version,
    origin: str,
    cdp_port: int,
    expected_chrome_major: int,
    timezone: str,
    state_dir: str,
) -> str:
    """Read cookies from Chrome and write to checkpoint.

    Returns "skip", "ok", or "capture_failed:<typename>".
    Does not modify account state or touch the database.
    Cookie values are never written to the log.
    """
    path = _checkpoint_path(state_dir, account_id, version, origin)

    if path.exists():
        try:
            if time.time() - path.stat().st_mtime < MIN_REFRESH_GAP:
                return "skip"
        except OSError:
            pass

    try:
        result = await capture(cdp_port, expected_chrome_major, timezone)
    except Exception as exc:
        return f"capture_failed:{type(exc).__name__}"

    fallback_expiry = time.time() + 86400 * 30
    cookies: dict[str, str] = {}
    expires_map: dict[str, float] = {}

    for cookie in result.get("cookies", []):
        if any(k in cookie for k in ("partitionKey", "partitionKeyOpaque",
                                      "partitioned", "partition_key")):
            continue
        name = cookie["name"]
        cookies[name] = cookie["value"]
        raw_exp = cookie.get("expires", -1)
        expires_map[name] = (
            float(raw_exp)
            if isinstance(raw_exp, (int, float)) and raw_exp > 0
            else fallback_expiry
        )

    identity = {"account_id": account_id, "version": version, "origin": origin}
    payload = {"identity": identity, "cookies": cookies, "expires": expires_map}

    root = path.parent
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(payload, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        dir_fd = os.open(root, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except Exception as exc:
        log.error(
            "cookie sync write failed for account %s: %s",
            account_id, type(exc).__name__,
        )
        with contextlib.suppress(OSError):
            temp.unlink(missing_ok=True)
        return f"capture_failed:{type(exc).__name__}"

    return "ok"


async def sync_loop(get_active_accounts, state_dir: str) -> None:
    """Periodically sync cookies for all active accounts.

    get_active_accounts() must return an iterable of dicts with keys:
    account_id, version, origin, cdp_port, expected_chrome_major, timezone.
    """
    while True:
        try:
            accounts = list(get_active_accounts())
        except Exception as exc:  # noqa: BLE001
            log.warning("cookie sync: could not list accounts: %s", type(exc).__name__)
            accounts = []

        for account in accounts:
            try:
                outcome = await sync_one(
                    account_id=account["account_id"],
                    version=account["version"],
                    origin=account["origin"],
                    cdp_port=account["cdp_port"],
                    expected_chrome_major=account["expected_chrome_major"],
                    timezone=account["timezone"],
                    state_dir=state_dir,
                )
                if outcome not in ("ok", "skip"):
                    log.warning(
                        "cookie sync for account %s: %s",
                        account.get("account_id", "?"),
                        outcome,
                    )
            except Exception as exc:  # noqa: BLE001
                log.error(
                    "cookie sync unexpected error for account %s: %s",
                    account.get("account_id", "?"),
                    type(exc).__name__,
                )
            await asyncio.sleep(30)

        await asyncio.sleep(SYNC_INTERVAL)
