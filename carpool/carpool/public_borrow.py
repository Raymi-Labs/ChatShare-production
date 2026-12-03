"""Durable return of a cross-site seat without touching the shared database."""
import asyncio
import logging

from . import clock, public_quota
from .control_alloc import AllocUnavailable

RESERVE_WINDOW = 15
RETURN_INTERVAL = 15
RETURN_BATCH = 12
log = logging.getLogger(__name__)


async def reconcile_legacy(db, alloc):
    rows = await db.read(lambda c:c.execute(
        """SELECT lease_id,account_id,created_at FROM pb_leases
           WHERE external=1 AND released_at IS NULL AND shared_expires_at IS NULL
           ORDER BY created_at,lease_id LIMIT ?""", (RETURN_BATCH,)).fetchall())

    async def reconcile(row):
        lease_id, account_id, created_at = row
        try:
            deadline = await alloc.public_deadline(lease_id, account_id)
        except AllocUnavailable:
            log.warning('shared deadline lookup deferred lease_id=%s', lease_id)
            return

        def save(c):
            at = clock.now()
            # An absent hold cannot authorize continued use. Preserve time
            # already consumed and bill no time after this reconciliation.
            end = max(created_at, deadline if deadline is not None else at)
            if not c.execute("""UPDATE pb_leases SET shared_expires_at=?
                WHERE lease_id=? AND released_at IS NULL AND shared_expires_at IS NULL""",
                (end,lease_id)).rowcount:
                return
            c.execute("""UPDATE pb_quota_leases SET deadline=min(deadline,?),
                reserved_until=min(reserved_until,?) WHERE lease_id=?""",(end,end,lease_id))
            public_quota.expire_borrowed_on(c,at)

        await db.run(save)

    await asyncio.gather(*(reconcile(row) for row in rows))


async def return_one(db, alloc, lease_id):
    try:
        await alloc.release(lease_id)
    except AllocUnavailable:
        log.warning('shared lease return deferred lease_id=%s', lease_id)
        await db.run(lambda c: c.execute(
            "UPDATE pb_borrow_returns SET due_at=? WHERE lease_id=?",
            (clock.now()+RETURN_INTERVAL, lease_id)))
        return
    await db.run(lambda c: c.execute("DELETE FROM pb_borrow_returns WHERE lease_id=?", (lease_id,)))


async def return_due(db, alloc):
    # Order this scan after any in-flight local attach. A plain read could see
    # the old intent at its deadline while a valid attach is still committing.
    due = await db.run(lambda c: [r[0] for r in c.execute(
        """SELECT r.lease_id FROM pb_borrow_returns r WHERE r.due_at<=?
           AND NOT EXISTS (SELECT 1 FROM pb_leases l WHERE l.lease_id=r.lease_id
                           AND l.released_at IS NULL)
           ORDER BY r.due_at,r.lease_id LIMIT ?""", (clock.now(), RETURN_BATCH))])
    await asyncio.gather(*(return_one(db, alloc, lease_id) for lease_id in due))
