"""Tests for open_profile.py — account lookup, command construction, cleanup."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# Load open_profile from its flat runtime path without package import.
_RUNTIME_DIR = Path(__file__).parent.parent / "control" / "runtime"
_MODULE_PATH = _RUNTIME_DIR / "open_profile.py"
spec = importlib.util.spec_from_file_location("open_profile", _MODULE_PATH)
op = importlib.util.module_from_spec(spec)
spec.loader.exec_module(op)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_worker_config(db_path: str) -> dict:
    return {"db": db_path, "slot_routes": {"vm-plus-pool-1": {"tiers": ["plus"]}}}


def _make_db(path: str, account_id: str, slot_id: str) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE accounts (account_id TEXT PRIMARY KEY, slot_id TEXT)"
        )
        conn.execute(
            "INSERT INTO accounts VALUES (?, ?)", (account_id, slot_id)
        )


# ---------------------------------------------------------------------------
# Unit tests
# ---------------------------------------------------------------------------


class TestLoadWorkerConfig:
    def test_loads_from_explicit_path(self, tmp_path):
        cfg = {"db": "/state/carpool.db", "slot_routes": {}}
        p = tmp_path / "worker.json"
        p.write_text(json.dumps(cfg))
        assert op.load_worker_config(str(p)) == cfg

    def test_loads_from_env_var(self, tmp_path, monkeypatch):
        cfg = {"db": "/state/x.db"}
        p = tmp_path / "w.json"
        p.write_text(json.dumps(cfg))
        monkeypatch.setenv("WORKER_CONFIG", str(p))
        assert op.load_worker_config() == cfg


class TestFindSlotForAccount:
    def test_returns_slot_for_known_account(self, tmp_path):
        db = str(tmp_path / "state.db")
        _make_db(db, "acc-abc", "vm-plus-pool-1")
        assert op.find_slot_for_account(db, "acc-abc") == "vm-plus-pool-1"

    def test_raises_for_unknown_account(self, tmp_path):
        db = str(tmp_path / "state.db")
        _make_db(db, "acc-abc", "vm-plus-pool-1")
        with pytest.raises(ValueError, match="account not found"):
            op.find_slot_for_account(db, "acc-zzz")

    def test_raises_when_slot_empty(self, tmp_path):
        db = str(tmp_path / "state.db")
        _make_db(db, "acc-empty", "")
        with pytest.raises(ValueError, match="no assigned slot"):
            op.find_slot_for_account(db, "acc-empty")


class TestProfilesDirForSlot:
    def test_pattern_expansion(self):
        result = op.profiles_dir_for_slot("vm-plus-pool-1")
        assert result == "/var/lib/chatshare-linux-chrome/vm-plus-pool-1/profiles"


class TestBuildSshfsCommand:
    def test_sshfs_command_structure(self):
        cmd = op.build_sshfs_command("my-server", "/remote/profiles", "/local/mnt")
        assert cmd[0] == "sshfs"
        assert cmd[1] == "my-server:/remote/profiles"
        assert cmd[2] == "/local/mnt"
        # reconnect option must be present
        assert "-o" in cmd
        assert "reconnect" in cmd


class TestOpenProfile:
    """Integration-level: mock sshfs, Chrome, and input; verify cleanup runs."""

    def _run(self, tmp_path, account_id="acc-1", slot_id="vm-plus-pool-1",
             ssh_host="my-server", raise_in_chrome=False):
        db = str(tmp_path / "state.db")
        _make_db(db, account_id, slot_id)
        cfg_path = tmp_path / "worker.json"
        cfg_path.write_text(json.dumps(_make_worker_config(db)))

        mock_proc = MagicMock()
        mock_proc.poll.return_value = None  # Chrome still running when Enter pressed

        with patch.object(op, "load_worker_config",
                          return_value=_make_worker_config(db)) as mock_cfg, \
             patch.object(op, "find_local_chrome",
                          return_value="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"), \
             patch("subprocess.run") as mock_run, \
             patch("subprocess.Popen", return_value=mock_proc) as mock_popen, \
             patch("builtins.input", return_value=""), \
             patch.object(op, "unmount") as mock_unmount:

            mock_cfg.return_value = _make_worker_config(db)

            if raise_in_chrome:
                mock_popen.side_effect = OSError("chrome not found")
                with pytest.raises(OSError):
                    op.open_profile(account_id, ssh_host,
                                    worker_config_path=str(cfg_path))
            else:
                op.open_profile(account_id, ssh_host,
                                worker_config_path=str(cfg_path))

            return mock_run, mock_popen, mock_unmount, mock_proc

    def test_sshfs_called_with_correct_remote_path(self, tmp_path):
        mock_run, _, _, _ = self._run(tmp_path)
        sshfs_call = mock_run.call_args_list[0]
        cmd = sshfs_call[0][0]
        assert cmd[0] == "sshfs"
        assert "vm-plus-pool-1/profiles" in cmd[1]

    def test_chrome_launched_with_user_data_dir(self, tmp_path):
        _, mock_popen, _, _ = self._run(tmp_path)
        chrome_args = mock_popen.call_args[0][0]
        assert any("--user-data-dir=" in arg for arg in chrome_args)
        assert any("--no-first-run" in arg for arg in chrome_args)
        assert any("--disable-sync" in arg for arg in chrome_args)

    def test_unmount_called_on_normal_exit(self, tmp_path):
        _, _, mock_unmount, _ = self._run(tmp_path)
        mock_unmount.assert_called_once()

    def test_unmount_called_even_when_chrome_raises(self, tmp_path):
        _, _, mock_unmount, _ = self._run(tmp_path, raise_in_chrome=True)
        mock_unmount.assert_called_once()

    def test_chrome_terminated_on_enter(self, tmp_path):
        _, _, _, mock_proc = self._run(tmp_path)
        mock_proc.terminate.assert_called_once()
