"""Resolve an active commercial seat for an internal file check."""

from . import public_benefit, runtime, serviceability


def binding_on(conn, account_id, seat, conversation, instance_id, at):
    owner = runtime.active_owner_on(conn, account_id, at)
    if owner is None or owner.instance_id != instance_id or not serviceability.serviceable_on(conn, account_id):
        return None
    rows = conn.execute(
        "SELECT l.* FROM pb_content content JOIN pb_leases l"
        " ON l.owner_id=content.owner_id AND l.account_id=content.account_id"
        " JOIN commerce_grants g ON g.grant_id=l.lease_id"
        " WHERE content.account_id=? AND content.content_id=? AND l.owner_id=?"
        " AND l.released_at IS NULL AND l.expires_at>? AND l.tier IN ('plus','pro')"
        " AND g.pool_policy IN ('shared_3','shared_5') LIMIT 2",
        (account_id, conversation, seat[3:], at),
    ).fetchall()
    if len(rows) != 1:
        return None
    row = rows[0]
    lease = public_benefit.Lease(row['lease_id'], row['account_id'], row['tier'], row['owner_id'])
    if lease.seat != seat:
        return None
    return {'binding_id': lease.binding_id, 'lease_id': lease.lease_id, 'ends_at': row['expires_at']}
