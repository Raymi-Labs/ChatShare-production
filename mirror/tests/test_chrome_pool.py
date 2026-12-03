"""Tests for ChromePool: process lifecycle, LRU eviction, checkpoint freshness."""

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import types as _types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_RUNTIME_DIR = Path(__file__).parent.parent / "control" / "runtime"
_POOL_PATH = _RUNTIME_DIR / "chrome_pool.py"

spec = importlib.util.spec_from_file_location("chrome_pool", _POOL_PATH)
chrome_pool_mod = importlib.util.module_from_spec(spec)
_cookie_sync_stub = _types.ModuleType("cookie_sync")
_cookie_sync_stub.sync_one = AsyncMock(return_value="ok")
sys.modules.setdefault("cookie_sync", _cookie_sync_stub)

spec.loader.exec_module(chrome_pool_mod)
ChromePool = chrome_pool_mod.ChromePool
ChromeSlot = chrome_pool_mod.ChromeSlot


def _make_pool(tmp_path, max_active=5, accounts=None):
    if accounts is None:
        accounts = {
            "acc-1": {"proxy": "socks5://127.0.0.1:1080", "version": 1,
                      "origin": "https://chatgpt.com/", "chrome_major": 150, "timezone": "UTC"},
            "acc-2": {"proxy": "socks5://127.0.0.1:1081", "version": 1,
                      "origin": "https://chatgpt.com/", "chrome_major": 150, "timezone": "UTC"},
            "acc-3": {"proxy": "socks5://127.0.0.1:1082", "version": 1,
                      "origin": "https://chatgpt.com/", "chrome_major": 150, "timezone": "UTC"},
        }
    cfg = {
        "profiles_dir": str(tmp_path / "profiles"),
        "state_dir": str(tmp_path / "state"),
        "chrome_bin": "/usr/bin/google-chrome",
        "chrome_flags": [],
        "cdp_base_port": 19300,
        "max_active": max_active,
        "warm_ttl": 7200,
        "accounts": accounts,
    }
    return ChromePool(cfg)


def _alive_popen():
    p = MagicMock()
    p.poll.return_value = None
    p.wait.return_value = 0
    return p


def _dead_popen():
    p = MagicMock()
    p.poll.return_value = 1
    return p


def _write_checkpoint(pool, account_id, age_secs=0):
    acc = pool._accounts[account_id]
    path = pool._checkpoint_path(account_id, acc["version"], acc["origin"])
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(json.dumps({"identity": {}}))
    mtime = time.time() - age_secs
    os.utime(path, (mtime, mtime))
    return path


async def test_l0_alive_process_cdp_responds(tmp_path):
    """L0: alive process + CDP responds -> return port immediately."""
    pool = _make_pool(tmp_path)
    with patch("subprocess.Popen") as mock_popen:
        proc = _alive_popen()
        mock_popen.return_value = proc

        with patch.object(pool, "_probe_cdp", return_value=True):
            port = await pool.ensure_warm("acc-1")

    assert port == pool._slots["acc-1"].cdp_port


async def test_l2_no_process_fresh_checkpoint(tmp_path):
    """L2: no process, fresh checkpoint -> return None, background warmup fires."""
    pool = _make_pool(tmp_path)
    _write_checkpoint(pool, "acc-1", age_secs=100)

    with patch("subprocess.Popen") as mock_popen, \
            patch.object(pool, "_probe_cdp", return_value=True):
        mock_popen.return_value = _alive_popen()
        result = await pool.ensure_warm("acc-1")

    assert result is None
    slot = pool._slots["acc-1"]
    assert slot.warmup_task is not None
    slot.warmup_task.cancel()
    with pytest.raises((asyncio.CancelledError, Exception)):
        await slot.warmup_task


async def test_l3_no_process_no_checkpoint(tmp_path):
    """L3: no process, no checkpoint -> await warmup, return port."""
    pool = _make_pool(tmp_path)

    with patch("subprocess.Popen") as mock_popen, \
            patch.object(pool, "_probe_cdp", return_value=True):
        mock_popen.return_value = _alive_popen()
        port = await pool.ensure_warm("acc-1")

    assert port is not None
    assert port == pool._slots["acc-1"].cdp_port


async def test_lru_eviction_on_max_active(tmp_path):
    """LRU eviction: third start evicts least-recently-used slot."""
    pool = _make_pool(tmp_path, max_active=2)
    now = time.time()

    with patch("subprocess.Popen") as mock_popen, \
            patch.object(pool, "_probe_cdp", return_value=True):
        mock_popen.return_value = _alive_popen()

        await pool.ensure_warm("acc-1")
        await pool.ensure_warm("acc-2")

        pool._slots["acc-1"].last_active = now - 9000
        pool._slots["acc-2"].last_active = now - 100

        await pool.ensure_warm("acc-3")

    assert pool._slots["acc-1"].process is None
    assert pool._slots["acc-3"].process is not None


async def test_checkpoint_fresh_boundary(tmp_path):
    """checkpoint_fresh: file just inside 6h is fresh; just outside is stale."""
    pool = _make_pool(tmp_path)
    _THRESHOLD = 6 * 3600

    _write_checkpoint(pool, "acc-1", age_secs=_THRESHOLD - 60)
    assert pool.checkpoint_fresh("acc-1") is True

    _write_checkpoint(pool, "acc-1", age_secs=_THRESHOLD + 60)
    assert pool.checkpoint_fresh("acc-1") is False


async def test_checkpoint_absent_is_stale(tmp_path):
    pool = _make_pool(tmp_path)
    assert pool.checkpoint_fresh("acc-1") is False


async def test_process_crash_triggers_respawn(tmp_path):
    """Crashed process (poll() != None) is detected and Chrome is restarted."""
    pool = _make_pool(tmp_path)

    dead = _dead_popen()

    with patch("subprocess.Popen") as mock_popen, \
            patch.object(pool, "_probe_cdp", return_value=True):
        mock_popen.return_value = _alive_popen()
        pool._slots["acc-1"] = ChromeSlot(
            account_id="acc-1",
            cdp_port=19300,
            proxy="",
            profile_dir=tmp_path / "profiles" / "acc-1",
            process=dead,
        )
        port = await pool.ensure_warm("acc-1")

    assert port is not None


async def test_active_accounts_only_live(tmp_path):
    """active_accounts returns only slots with live Chrome processes."""
    pool = _make_pool(tmp_path)

    alive = _alive_popen()
    pool._slots["acc-1"] = ChromeSlot(
        account_id="acc-1", cdp_port=19300, proxy="",
        profile_dir=tmp_path / "profiles" / "acc-1", process=alive,
    )
    pool._slots["acc-2"] = ChromeSlot(
        account_id="acc-2", cdp_port=19301, proxy="",
        profile_dir=tmp_path / "profiles" / "acc-2", process=None,
    )

    result = pool.active_accounts()
    assert len(result) == 1
    assert result[0]["account_id"] == "acc-1"
