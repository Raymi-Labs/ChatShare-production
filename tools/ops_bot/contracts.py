"""Read-only report semantics shared by the scheduled report and bot metrics."""
import os
import subprocess


def health_counts(conn):
    states = dict(conn.execute("""SELECT COALESCE(h.state, 'unchecked'), count(*)
        FROM accounts a LEFT JOIN account_health h ON h.account_id=a.account_id
        WHERE a.status='active' GROUP BY 1"""))
    return {"active_total": sum(states.values()), "ok": states.get('ok', 0),
            "session_dead": states.get('session_dead', 0),
            "other": sum(n for s, n in states.items() if s not in ('ok', 'session_dead')),
            "states": states}


def task_counts(conn, lo, hi):
    states = dict(conn.execute("""SELECT state,count(*) FROM pb_tasks
        WHERE started_at>=? AND started_at<? GROUP BY state""", (lo, hi)))
    done, failed = states.get('completed', 0), states.get('failed', 0)
    return {"total": sum(states.values()), "completed": done, "failed": failed,
            "cancelled": states.get('cancelled', 0),
            "unfinished": sum(n for s, n in states.items()
                if s not in ('completed', 'failed', 'cancelled')),
            "terminal_denominator": done + failed,
            "success_pct": round(100 * done / (done + failed), 1) if done + failed else None}


def feedback_counts(conn):
    rows = conn.execute("SELECT description FROM pb_feedback WHERE status='new'")
    total = synthetic = 0
    for (text,) in rows:
        total += 1
        synthetic += is_synthetic_feedback(text)
    return total - synthetic, synthetic


def is_synthetic_feedback(text):
    return any(mark in (text or '') for mark in ('运维合成测试', '运维验收测试'))


def backup_age_hours(path, now):
    # Only a local artifact observation, not an offsite acknowledgement.
    stamps = [e.stat().st_mtime for e in os.scandir(path)
              if e.is_file(follow_symlinks=False) and e.name.endswith('.cms')]
    return max(0, (now - max(stamps)) / 3600) if stamps else None


def command(cmd, timeout=25):
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        # Do not persist arbitrary stderr or command parameters.
        raise RuntimeError('command_failed')
    return result.stdout.strip()
