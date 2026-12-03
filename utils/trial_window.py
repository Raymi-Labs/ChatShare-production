"""One-hour Plus trials; count-based grants remain valid for existing users."""
from contextlib import closing
import time

from utils import store

SECONDS = 3600


def get(conn, email, seed):
    row = conn.execute('SELECT started_at,expires_at FROM trial_windows WHERE email=? AND seed=?',
                       (email, seed)).fetchone()
    return None if row is None else {'started_at': row[0], 'expires_at': row[1]}


def available(window, now, *, pending=False):
    return bool(window and ((window['started_at'] is None and pending) or
                           (window['expires_at'] is not None and now < window['expires_at'])))


def start(email, seed, now=None):
    ts = int(time.time()) if now is None else now
    with store._WRITE_LOCK, closing(store._connect()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        if conn.execute("SELECT 1 FROM promotion_claims c JOIN user_auth a ON a.user_id=c.user_id WHERE a.email=? AND c.eligibility_group NOT LIKE 'referral:%'", (email,)).fetchone():
            return False
        if conn.execute('SELECT 1 FROM newcomer_experience n JOIN user_auth a ON a.user_id=n.user_id WHERE a.email=?', (email,)).fetchone():
            return False
        window = get(conn, email, seed)
        if window is None:
            return True  # Legacy count grant; caller has verified eligibility.
        if not conn.execute("SELECT 1 FROM user_auth WHERE email=? AND seed=? AND status='active'",
                            (email, seed)).fetchone() or conn.execute(
                "SELECT 1 FROM orders WHERE email=? AND status='paid'", (email,)).fetchone():
            return False
        if window['started_at'] is None:
            conn.execute('UPDATE trial_windows SET started_at=?,expires_at=? WHERE email=? AND seed=? AND started_at IS NULL',
                         (ts, ts + SECONDS, email, seed))
            return True
        return available(window, ts)


def convert_unused(conn):
    """One-time rollout: preserve used/in-flight grants and never restart a timer."""
    if conn.execute("SELECT 1 FROM meta WHERE key='trial.hour.rollout.v1'").fetchone():
        return
    conn.execute('''INSERT OR IGNORE INTO trial_windows(email,seed)
        SELECT g.email,g.seed FROM trial_grants g WHERE g.tier='plus' AND g.total>0 AND g.used=0
        AND NOT EXISTS(SELECT 1 FROM trial_reservations r WHERE r.email=g.email)
        AND NOT EXISTS(SELECT 1 FROM orders o WHERE o.email=g.email AND o.status='paid')''')
    conn.execute("INSERT INTO meta(key,value) VALUES('trial.hour.rollout.v1','1')")


def candidates(conn, tier, now):
    """Only explicitly designated welfare accounts, least mounted users first."""
    from utils import promotion_pool
    return promotion_pool.candidates(conn, tier, now)
