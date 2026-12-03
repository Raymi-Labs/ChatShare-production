"""Tests for cookie_sync integration into browser-worker runtime service."""

import asyncio
import hashlib
import importlib.util
import json
import sys
import tempfile
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

# --- load service.py by path, stubbing its flat-script imports first --------

_RUNTIME_DIR = Path(__file__).parent.parent / "control" / "runtime"


def _load_service():
    """Load service.py with minimal stubs so no live processes are needed."""
    # capture may already be in sys.modules (installed by test_cookie_sync.py);
    # augment it rather than replacing, to avoid disturbing other tests.
    _cm = MagicMock()
    _cm.__enter__ = MagicMock(return_value=None)
    _cm.__exit__ = MagicMock(return_value=False)
    _phase_factory = MagicMock(return_value=_cm)

    existing_capture = sys.modules.get("capture")
    if existing_capture is None:
        _capture_stub = types.ModuleType("capture")
        _capture_stub.capture = AsyncMock()
        sys.modules["capture"] = _capture_stub
    else:
        _capture_stub = existing_capture
    if not hasattr(_capture_stub, "phase"):
        _capture_stub.phase = _phase_factory
    if not hasattr(_capture_stub, "enable_safe_diagnostics"):
        _capture_stub.enable_safe_diagnostics = MagicMock()

    if "proxy_bridge" not in sys.modules:
        _bridge_stub = types.ModuleType("proxy_bridge")
        _bridge_stub.start = AsyncMock()
        sys.modules["proxy_bridge"] = _bridge_stub

    if "cookie_sync" not in sys.modules:
        _cookie_sync_stub = types.ModuleType("cookie_sync")
        _cookie_sync_stub.sync_loop = AsyncMock()
        sys.modules["cookie_sync"] = _cookie_sync_stub

    spec = importlib.util.spec_from_file_location(
        "service_under_test", _RUNTIME_DIR / "service.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


service = _load_service()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _minimal_cfg(state_dir: str) -> dict:
    return {
        "api_key": "a" * 32,
        "chrome_version": "130.0.6723.117",
        "cdp_port": 9223,
        "profiles_dir": str(Path(state_dir) / "profiles"),
        "state_dir": state_dir,
        "slots": {"slot-0": {"timezone": "Asia/Shanghai"}},
    }


def _write_checkpoint(checkpoint_dir: Path, account_id: str, version=1,
                      origin="https://chatgpt.com/") -> Path:
    identity = {"account_id": account_id, "version": version, "origin": origin}
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    path = checkpoint_dir / (key + ".json")
    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"identity": identity, "cookies": {}, "expires": {}}))
    return path


# ---------------------------------------------------------------------------
# Test 1: lifespan creates the sync task and cancels it on exit
# ---------------------------------------------------------------------------

async def test_background_task_starts_and_cancels():
    """_cookie_sync_background is started as a task and cancelled on lifespan exit."""
    with tempfile.TemporaryDirectory() as state_dir:
        cfg = _minimal_cfg(state_dir)
        mock_runtime = MagicMock()
        mock_runtime.current = None

        started = asyncio.Event()
        cancelled_cleanly = False

        async def fake_sync_loop(get_active_accounts, sd):
            started.set()
            # Block until cancelled.
            try:
                await asyncio.sleep(9999)
            except asyncio.CancelledError:
                nonlocal cancelled_cleanly
                cancelled_cleanly = True
                raise

        # Patch the cookie_sync reference inside the loaded module.
        mock_cs = types.ModuleType("cookie_sync")
        mock_cs.sync_loop = fake_sync_loop
        with patch.object(service, "cookie_sync", mock_cs):
            task = asyncio.create_task(
                service._cookie_sync_background(cfg, mock_runtime)
            )
            # Let the coroutine reach its await point.
            await asyncio.wait_for(started.wait(), timeout=2)
            assert not task.done(), "task should still be running"

            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        assert cancelled_cleanly, "CancelledError should propagate from sync_loop"
        assert task.done()


# ---------------------------------------------------------------------------
# Test 2: get_active_accounts reads account list from checkpoint files
# ---------------------------------------------------------------------------

async def test_get_active_accounts_from_checkpoints():
    """get_active_accounts correctly reads account ids from on-disk checkpoints."""
    with tempfile.TemporaryDirectory() as state_dir:
        cfg = _minimal_cfg(state_dir)
        checkpoint_dir = Path(state_dir) / "cookie-checkpoints"

        _write_checkpoint(checkpoint_dir, "acc-alpha", version=1)
        _write_checkpoint(checkpoint_dir, "acc-beta", version=2)

        mock_runtime = MagicMock()
        mock_runtime.current = None  # no live session

        captured: list = []

        async def capturing_sync_loop(get_active_accounts, sd):
            captured.extend(get_active_accounts())
            # Return immediately so the background task finishes.

        mock_cs = types.ModuleType("cookie_sync")
        mock_cs.sync_loop = capturing_sync_loop
        with patch.object(service, "cookie_sync", mock_cs):
            await service._cookie_sync_background(cfg, mock_runtime)

        account_ids = {a["account_id"] for a in captured}
        assert "acc-alpha" in account_ids, f"acc-alpha missing from {account_ids}"
        assert "acc-beta" in account_ids, f"acc-beta missing from {account_ids}"
        for a in captured:
            assert a["cdp_port"] == 9223
            assert a["expected_chrome_major"] == 130
            assert a["timezone"] == "Asia/Shanghai"
