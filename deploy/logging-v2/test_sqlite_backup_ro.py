"""sqlite_backup_ro.py: read-only online backup used before the commercial swap (plan 4.5, review N2)."""
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import sqlite_backup_ro as sb  # noqa: E402


def live_db(path: Path, rows: int = 2000) -> Path:
    c = sqlite3.connect(path)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE pb_tasks(task_id TEXT, state TEXT)")
    c.executemany("INSERT INTO pb_tasks VALUES (?, 'done')", [(str(i),) for i in range(rows)])
    c.commit()
    c.close()
    return path


def test_copy_is_complete_private_and_checked(tmp_path):
    src = live_db(tmp_path / "mirror.sqlite3")
    dst = tmp_path / "rel" / "db-backup" / "control.before.sqlite3"
    out = sb.backup(str(src), str(dst))
    assert out["tables"] == 1
    assert stat.S_IMODE(dst.stat().st_mode) == 0o600
    assert stat.S_IMODE(dst.parent.stat().st_mode) == 0o700
    assert sqlite3.connect(dst).execute("SELECT count(*) FROM pb_tasks").fetchone()[0] == 2000


def test_does_not_block_a_concurrent_writer(tmp_path):
    src = live_db(tmp_path / "mirror.sqlite3")
    writer = sqlite3.connect(src, timeout=0)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO pb_tasks VALUES ('uncommitted', 'running')")
    sb.backup(str(src), str(tmp_path / "b" / "copy.sqlite3"))       # must not need the write lock
    writer.commit()
    writer.close()
    copy = sqlite3.connect(tmp_path / "b" / "copy.sqlite3")
    assert copy.execute("SELECT count(*) FROM pb_tasks WHERE task_id='uncommitted'").fetchone()[0] == 0


def test_refuses_existing_directory(tmp_path):
    src = live_db(tmp_path / "mirror.sqlite3")
    (tmp_path / "exists").mkdir()
    with pytest.raises(FileExistsError):
        sb.backup(str(src), str(tmp_path / "exists" / "copy.sqlite3"))


def test_missing_source_fails_before_creating_anything(tmp_path):
    with pytest.raises(SystemExit):
        sb.backup(str(tmp_path / "nope.sqlite3"), str(tmp_path / "d" / "copy.sqlite3"))
    assert not (tmp_path / "d").exists()


def test_cli_exit_code_stops_a_set_e_wrapper(tmp_path):
    script = HERE / "sqlite_backup_ro.py"
    wrapper = f'set -e; "{sys.executable}" -I "{script}" "{tmp_path}/nope.sqlite3" "{tmp_path}/d/c.sqlite3"; echo APPLY'
    run = subprocess.run(["bash", "-c", wrapper], capture_output=True, text=True)
    assert run.returncode != 0 and "APPLY" not in run.stdout
