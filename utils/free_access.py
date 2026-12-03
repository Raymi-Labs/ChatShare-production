"""Registered-user Free fleet mounts, without Orders, paid Seats or trial quota.

Bindings use stable account IDs. Only entry may replace a failed binding; an
in-flight session can never silently switch its upstream execution identity.
"""
from dataclasses import asdict, dataclass
import hashlib
import json

from utils import store

PREFIX = 'chat.free-access.v1:'


@dataclass(frozen=True)
class Mount:
    account_id: str
    generation: int


def read(conn, uid):
    row = conn.execute('SELECT value FROM meta WHERE key=?', (PREFIX + uid,)).fetchone()
    return Mount(**json.loads(row[0])) if row else None


def live(conn, uid, now, *, new_entry=False):
    user = conn.execute('SELECT seed,status FROM user_auth WHERE user_id=?', (uid,)).fetchone()
    if not user or user[1] != 'active':
        return None
    previous = read(conn, uid)
    from utils.seed_lifecycle import _candidate_denial

    def eligible(aid):
        row = conn.execute('SELECT token,plan_type,status FROM accounts WHERE account_id=?', (aid,)).fetchone()
        if not row or tuple(row[1:]) != ('free', 'healthy'):
            return False
        if new_entry:
            return not _candidate_denial(conn, row[0], 'free', user[0], 0, 'shared', now, trial=True)
        # Match paid/trial sessions: transient cooldown and periodic proof TTL
        # govern new admission, not existing cookie identity or history reads.
        # Request protection and the scheduled fleet checks remain in force.
        return True

    if previous and eligible(previous.account_id):
        return previous
    if not new_entry:
        return None
    # Rendezvous hashing spreads first mounts without a capacity counter. Keep
    # healthy existing mounts when the fleet grows, preserving their history.
    candidates = [row[0] for row in conn.execute("SELECT account_id FROM accounts WHERE plan_type='free'")]
    candidates.sort(key=lambda aid: hashlib.sha256((uid + ':' + aid).encode()).digest(), reverse=True)
    aid = next((aid for aid in candidates if eligible(aid)), None)
    if not aid:
        return None
    mount = Mount(aid, previous.generation + 1 if previous else 1)
    conn.execute('INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                 (PREFIX + uid, json.dumps(asdict(mount))))
    return mount
