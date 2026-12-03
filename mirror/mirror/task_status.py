"""Bounded, content-free current-turn status; never an authorization source.

Durable recovery remains owned by the control service. Losing these hints on
restart produces unknown, never success or a new generation.
"""
from dataclasses import dataclass, field
import time

LIMIT = 2048
RETENTION = 3600


@dataclass
class Status:
    owner: tuple
    state: str = 'receiving'
    conversation: str = ''
    updated: float = field(default_factory=time.monotonic)


def owner(who):
    return who.account_id, who.seat, who.binding_id


def records(pool):
    if not hasattr(pool, '_turn_status'):
        pool._turn_status = {}
    rows = pool._turn_status
    now = time.monotonic()
    for key, row in tuple(rows.items()):
        if now - row.updated > RETENTION:
            del rows[key]
    return rows


def start(pool, task_id, who):
    rows = records(pool)
    while len(rows) >= LIMIT:
        del rows[next(iter(rows))]
    rows[task_id] = Status(owner(who))


def update(pool, task_id, *, state=None, conversation=None):
    row = records(pool).get(task_id)
    if row is None:
        return
    if state:
        row.state = state
    if conversation:
        from .research import identifier
        if identifier(conversation):
            row.conversation = conversation
    row.updated = time.monotonic()


def snapshot(pool, task_id, who):
    row = records(pool).get(task_id)
    if row is None or row.owner != owner(who):
        return {'state': 'unknown', 'conversation': ''}
    result = {'state': row.state, 'conversation': row.conversation}
    worker = getattr(pool, '_workers', {}).get(who.account_id)
    if row.state == 'checking' and worker is not None:
        from .history_cooldown import remaining
        wait = remaining(worker.gate)
        if wait:
            result.update(state='limited', retry_after=wait)
    return result
