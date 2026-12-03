"""Tests for cookie_sync and CheckpointJar.reload_if_newer."""

import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock

# cookie_sync.py lives in a flat scripts directory; load it by path.
_RUNTIME_DIR = Path(__file__).parent.parent / "control" / "runtime"
_COOKIE_SYNC_PATH = _RUNTIME_DIR / "cookie_sync.py"

spec = importlib.util.spec_from_file_location("cookie_sync", _COOKIE_SYNC_PATH)
cookie_sync = importlib.util.module_from_spec(spec)
# Inject a stub for `capture` so the import succeeds without a live Chrome.
import types as _types

_capture_stub = _types.ModuleType("capture")
_capture_stub.capture = AsyncMock()
sys.modules.setdefault("capture", _capture_stub)
spec.loader.exec_module(cookie_sync)

from mirror.cookie_checkpoint import CheckpointJar

COOKIE_ST = "__Secure-next-auth.session-token"
COOKIE_DID = "oai-did"


def _make_capture_result(st_value="st-secret", did_value="did-abc"):
    """Fake result matching capture()'s return shape."""
    return {
        "schema_version": 2,
        "cookies": [
            {
                "name": COOKIE_ST,
                "value": st_value,
                "domain": "chatgpt.com",
                "path": "/",
                "expires": time.time() + 86400 * 7,
            },
            {
                "name": COOKIE_DID,
                "value": did_value,
                "domain": "chatgpt.com",
                "path": "/",
                "expires": time.time() + 86400 * 365,
            },
        ],
        "client_profile": {},
        "user_agent": "Mozilla/5.0 Chrome/130.0",
        "exit_ip": "1.2.3.4",
    }


async def test_sync_one_writes_checkpoint():
    """sync_one writes a correctly shaped checkpoint file."""
    with tempfile.TemporaryDirectory() as state_dir:
        capture_result = _make_capture_result()
        cookie_sync.capture = AsyncMock(return_value=capture_result)

        outcome = await cookie_sync.sync_one(
            account_id="acc-1",
            version=3,
            origin="https://chatgpt.com/",
            cdp_port=9222,
            expected_chrome_major=130,
            timezone="UTC",
            state_dir=state_dir,
        )

        assert outcome == "ok", f"expected 'ok', got {outcome!r}"

        identity = {
            "account_id": "acc-1",
            "version": 3,
            "origin": "https://chatgpt.com/",
        }
        key = hashlib.sha256(
            json.dumps(identity, sort_keys=True).encode()
        ).hexdigest()
        path = Path(state_dir) / "cookie-checkpoints" / (key + ".json")

        assert path.exists(), "checkpoint file not created"
        assert path.stat().st_mode & 0o777 == 0o600, "wrong file permissions"

        data = json.loads(path.read_text())
        assert data["identity"] == identity
        assert isinstance(data["cookies"], dict)
        assert data["cookies"][COOKIE_ST] == "st-secret"
        assert data["cookies"][COOKIE_DID] == "did-abc"
        assert isinstance(data["expires"], dict)
        for v in data["expires"].values():
            assert isinstance(v, float), f"expires value not float: {v!r}"


def test_reload_if_newer_loads_updated_file(tmp_path):
    """reload_if_newer updates in-memory state when the file is newer."""
    jar = CheckpointJar(
        {COOKIE_ST: "original"},
        "https://chatgpt.com/",
        str(tmp_path),
        "acc-reload",
        1,
        1,
    )

    assert jar.get(COOKIE_ST) == "original"

    new_cookies = {COOKIE_ST: "refreshed", COOKIE_DID: "did-new"}
    new_expires = {
        COOKIE_ST: time.time() + 86400,
        COOKIE_DID: time.time() + 86400 * 30,
    }
    new_data = {
        "identity": jar.identity,
        "cookies": new_cookies,
        "expires": new_expires,
    }

    temp = jar.path.with_suffix(".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(new_data, f)
    os.replace(temp, jar.path)
    # Push mtime strictly ahead of _last_mtime so reload detects the change.
    future = jar._last_mtime + 1
    os.utime(jar.path, (future, future))

    refreshed = jar.reload_if_newer()
    assert refreshed, "reload_if_newer should return True when file is newer"
    assert jar.get(COOKIE_ST) == "refreshed"
    assert jar.get(COOKIE_DID) == "did-new"

    jar.close()

