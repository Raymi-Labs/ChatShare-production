"""Baseline metrics are read-only and reproduce the measured feedback signals."""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / 'tools' / 'feedback_metrics.py'


def _db(path):
    c = sqlite3.connect(path)
    c.executescript('''
    CREATE TABLE accounts(account_id TEXT PRIMARY KEY, tier TEXT, status TEXT, purpose TEXT);
    CREATE TABLE account_health(account_id TEXT PRIMARY KEY, state TEXT, checked_at INTEGER);
    CREATE TABLE pb_owners(id INTEGER PRIMARY KEY, visitor_hash TEXT, account_id TEXT);
    CREATE TABLE pb_content(account_id TEXT, content_id TEXT, owner_id INTEGER, created_at INTEGER);
    CREATE TABLE pb_leases(lease_id TEXT, visitor_hash TEXT, account_id TEXT, tier TEXT, created_at INTEGER);
    ''')
    return c


def test_metrics_count_moves_and_unhealthy_leases_without_writing(tmp_path):
    path = tmp_path / 'public.sqlite3'
    c = _db(path)
    day = 1793548800  # 2026-11-02 00:00 Asia/Shanghai is 1793548800? computed by the tool's day bounds
    c.executemany('INSERT INTO accounts VALUES (?,?,?,?)', [('acct-A', 'plus', 'active', 'paid'),
                                                           ('acct-B', 'plus', 'active', 'paid')])
    c.execute("INSERT INTO account_health VALUES ('acct-B','session_dead',?)", (day,))
    c.execute("INSERT INTO pb_owners VALUES (1,'v1','acct-A')")
    c.execute("INSERT INTO pb_content VALUES ('acct-A','conv-1',1,?)", (day - 86400,))
    # Returning visitor: one lease back on A (same), one on B (moved, and B is unhealthy).
    c.executemany('INSERT INTO pb_leases VALUES (?,?,?,?,?)', [('l1', 'v1', 'acct-A', 'plus', day + 100),
                                                              ('l2', 'v1', 'acct-B', 'plus', day + 200)])
    c.commit()
    before = path.read_bytes()
    out = subprocess.run([sys.executable, str(TOOL), '--db', str(path), '--days', '1', '--now', str(day + 3600)],
                         capture_output=True, text=True, check=True)
    data = json.loads(out.stdout)
    today = data['revisit_moves'][-1]
    assert (today['revisits'], today['moved'], today['moved_pct']) == (2, 1, 50.0)
    assert data['leases_on_unhealthy'][-1]['new_leases_on_unhealthy'] == 1
    assert data['health_freshness']['unhealthy_active'] == 1
    assert path.read_bytes() == before
    # Read-only connection refuses writes even if a query tried.
    conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
    try:
        conn.execute('INSERT INTO accounts VALUES (1,2,3,4)')
        raise AssertionError('read-only connection accepted a write')
    except sqlite3.OperationalError:
        pass
