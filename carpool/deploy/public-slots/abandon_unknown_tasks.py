"""One-time operator-authorized release of pre-restart unknown task occupancy.

Preview is read-only. Apply requires the exact boot and reviewed count; a durable
backup and per-task audit preserve the fact that upstream completion is UNKNOWN.
No history, credential, account binding or task row is deleted.
"""
import argparse
import datetime
import json
import sqlite3
import subprocess
import time
from pathlib import Path

ROOT = Path('/home/ubuntu/chatshare-public-benefit/production')


def candidates(conn, boot):
    return conn.execute("SELECT t.task_id,t.lease_id,t.kind,t.started_at FROM pb_tasks t "
        "WHERE t.state='running' AND t.started_at<? AND t.conversation_id='' "
        "AND t.message_id='' AND t.tool_id='' AND NOT EXISTS "
        "(SELECT 1 FROM pb_task_files f WHERE f.task_id=t.task_id) ORDER BY t.task_id", (boot,)).fetchall()


def abandon_on(conn, boot, expected_count, at):
    rows = candidates(conn, boot)
    if len(rows) != expected_count:
        raise RuntimeError('Eligible set changed; review a fresh preview')
    for row in rows:
        conn.execute("UPDATE pb_tasks SET state='cancelled',finished_at=? WHERE task_id=? AND state='running'",
                     (at, row['task_id']))
        conn.execute('UPDATE pb_leases SET activity_at=MAX(activity_at,?) WHERE lease_id=?', (at, row['lease_id']))
        conn.execute('INSERT INTO audit_events(actor,action,target,detail,created_at) VALUES (?,?,?,?,?)',
            ('operator-approved-recovery', 'public.task.abandon', row['task_id'],
             'Local tracking abandoned after mirror restart; upstream state UNKNOWN; '
             'no conversation/message/tool/file reference. Not a successful completion.', at))
    return len(rows)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--apply', action='store_true')
    p.add_argument('--expected-boot', type=int)
    p.add_argument('--expected-count', type=int)
    args = p.parse_args()
    meta = json.loads(subprocess.check_output(['docker', 'inspect', 'chatshare-public-production-mirror-1']))[0]
    boot = int(datetime.datetime.fromisoformat(meta['State']['StartedAt'][:19]+'+00:00').timestamp())
    if meta['State']['Status'] != 'running':
        raise RuntimeError('Mirror must be running')
    path = ROOT / 'site-state/public.sqlite3'
    conn = sqlite3.connect(f'file:{path}?mode={"rw" if args.apply else "ro"}', uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = candidates(conn, boot)
        print(json.dumps({'mode': 'apply' if args.apply else 'preview', 'boot': boot,
                          'eligible_count': len(rows), 'upstream_state': 'UNKNOWN'}), flush=True)
        if not args.apply:
            return
        if args.expected_boot != boot or args.expected_count is None:
            raise RuntimeError('Explicit reviewed boot and count required')
        # Back up before the transaction, never replace the live DB on rollback.
        backup_dir = ROOT / 'releases' / f'unknown-tasks-{boot}'
        backup_dir.mkdir(mode=0o700, exist_ok=False)
        backup_path = backup_dir / 'before.sqlite3'
        backup = sqlite3.connect(backup_path)
        try:
            conn.backup(backup)
            if backup.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise RuntimeError('Backup verification failed')
        finally:
            backup.close()
            backup_path.chmod(0o600)
        conn.execute('BEGIN IMMEDIATE')
        changed = abandon_on(conn, boot, args.expected_count, int(time.time()))
        conn.commit()
        print(json.dumps({'released_local_occupancy': changed, 'successful_completions_written': 0,
                          'history_deleted': False, 'backup': str(backup_dir)}))
    finally:
        conn.close()


if __name__ == '__main__':
    main()
