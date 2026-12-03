"""TC-003: credential rotation works from a cold store-only process.

The regular pytest process preloads application modules and can hide an import
cycle under store._WRITE_LOCK. This regression imports only store in a fresh
child, with isolated synthetic SQLite/configuration. It must not prewarm globals
or antiban. A bounded timeout and child traceback distinguish a deadlock from
an assertion failure without printing account credentials.
"""
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest


_CHILD = textwrap.dedent('''
    import faulthandler
    import json

    faulthandler.enable()
    faulthandler.dump_traceback_later(4, repeat=False)
    from utils import store

    store.init_db()
    credentials = json.dumps({
        "access_token": "synthetic-access",
        "refresh_token": "synthetic-refresh",
        "session_token": "synthetic-session",
        "account_id": "synthetic-upstream-account",
    }, sort_keys=True)
    store.upsert_account("synthetic-old-session", token_type="session", plan_type="plus",
                         status="healthy", refresh_info=credentials, nickname="Cold account")
    original = store.get_account("synthetic-old-session")
    assert original and original["account_id"], "setup must create stable identity"
    print("cold-rename-started", flush=True)
    assert store.rename_account("synthetic-old-session", "synthetic-new-session"), "rotation failed"
    renamed = store.get_account("synthetic-new-session")
    assert renamed is not None, "new credential row missing"
    assert store.get_account("synthetic-old-session") is None, "old token remained routable"
    assert renamed["account_id"] == original["account_id"], "stable identity changed"
    assert renamed["credential_version"] == original["credential_version"] + 1, "rotation version wrong"
    assert renamed["refresh_info"] == credentials, "credential bundle lost"
    assert renamed["token_type"] == "session", "credential type lost"
    assert renamed["plan_type"] == "plus" and renamed["status"] == "healthy", "pool metadata lost"
    assert renamed["nickname"] == "Cold account", "operator metadata lost"
    assert len(store.list_accounts()) == 1, "rotation duplicated account"
    faulthandler.cancel_dump_traceback_later()
    print("cold-rename-complete", flush=True)
''')


def test_tc_003_cold_process_rename_preserves_identity_and_credentials(tmp_path):
    root = Path(__file__).resolve().parents[3]
    (tmp_path / 'data').mkdir()
    (tmp_path / 'version.txt').write_text('1.8.8-test\n', encoding='utf-8')
    # Do not inherit operator .env, paths or provider credentials. The only
    # production module explicitly imported by this child is utils.store.
    env = {
        'PATH': os.environ.get('PATH', ''),
        'PYTHONPATH': str(root),
        'PYTHON_DOTENV_DISABLED': '1',
        'PYTHONUNBUFFERED': '1',
        'FLEET_DB_PATH': str(tmp_path / 'data' / 'fleet.db'),
        'SESSION_DB_PATH': str(tmp_path / 'data' / 'sessions.db'),
        'ADMIN_PASSWORD': 'synthetic-admin',
        'ENABLE_GATEWAY': 'false',
        'ENABLE_ANTIBAN': 'false',
        'ENABLE_SESSION_STICKY': 'false',
        'SCHEDULED_REFRESH': 'false',
        'AUTO_SEED': 'true',
        'RANDOM_TOKEN': 'false',
    }
    timeout_failure = None
    try:
        result = subprocess.run([sys.executable, '-c', _CHILD], cwd=tmp_path,
                                env=env, capture_output=True, text=True, timeout=8)
    except subprocess.TimeoutExpired as exc:
        # subprocess.run kills and reaps the child before raising; no stuck
        # process survives this test. faulthandler exposes only call frames.
        output = exc.stdout or b''
        stderr = exc.stderr or b''
        if isinstance(output, bytes):
            output = output.decode('utf-8', errors='replace')
        if isinstance(stderr, bytes):
            stderr = stderr.decode('utf-8', errors='replace')
        phase = 'rename' if 'cold-rename-started' in output else 'startup'
        frames = '\n'.join(line for line in stderr.splitlines()
                           if 'File ' in line and ('/utils/' in line or '<string>' in line))
        timeout_failure = f'Cold store process exceeded 8 seconds during {phase}.\n{frames}'
    if timeout_failure is not None:
        pytest.fail(timeout_failure, pytrace=False)
    assert result.returncode == 0, result.stderr[-3500:]
    assert 'cold-rename-started' in result.stdout
    assert 'cold-rename-complete' in result.stdout
