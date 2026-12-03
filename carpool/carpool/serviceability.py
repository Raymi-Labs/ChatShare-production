"""Shared serving/selling eligibility; one joined read, no per-account queries."""
import json
import math

from . import clock, identity

SELECT = """SELECT a.*, e.egress_id AS found_egress, e.state AS egress_state, e.url AS egress_url,
    s.egress_id AS slot_egress, s.tiers AS slot_tiers,
    s.last_synced_at, s.status AS vm_status, s.schedulable, s.chrome_ready, s.last_error,
    s.exit_ip AS observed_ip, s.proxy_timezone AS observed_timezone,
    e.exit_ip AS approved_ip, e.timezone AS approved_timezone,
    c.session_token AS credential_session, c.jar AS credential_jar,
    c.cookie_expires AS credential_expires, c.binding_revision AS credential_binding
    FROM accounts a LEFT JOIN egress e ON e.egress_id=a.egress_id
    LEFT JOIN slot_snapshots s ON s.slot_id=a.slot_id
    LEFT JOIN account_credentials c ON c.account_id=a.account_id AND c.version=(
      SELECT MAX(version) FROM account_credentials WHERE account_id=a.account_id)"""


def has_auth_material(row):
    """Cookie/session mode only. An access token alone is not a renewable session."""
    session_name = "__Secure-next-auth.session-token"
    try:
        jar = json.loads(row["credential_jar"] or "{}")
        expires = json.loads(row["credential_expires"] or "{}")
        if not isinstance(jar, dict) or not isinstance(expires, dict) or any(
            not isinstance(k, str) or not isinstance(v, str) for k, v in jar.items()
        ):
            return False
        now = clock.now()
        for name, deadline in expires.items():
            if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
                return False
            if deadline <= now:
                jar.pop(name, None)
                if name.startswith(session_name):
                    return False
        token = row["credential_session"] or ""
        if token:
            return all(part.strip() for part in token.removeprefix("sess-").split("|||"))
        pieces = {k for k in jar if k.startswith(session_name + ".")}
        if session_name in jar:
            return bool(jar[session_name].strip()) and not pieces
        return bool(pieces) and pieces == {session_name + "." + str(i) for i in range(len(pieces))} and all(jar[k].strip() for k in pieces)
    except (ValueError, TypeError):
        return False



def serviceable(row):
    """Can this account keep serving the seats it already has?

    A legacy direct account (no slot) is still a valid upstream identity when
    its credentials and profile are intact. The strict slot checks belong to
    *new sales* (`eligible` below), not to the credentials path: conflating them
    made every pre-migration direct account unservable the moment the new code
    was deployed. Serviceability restores that traffic; it does not make the
    account sellable again.
    """
    if not (row['status'] == 'active' and has_auth_material(row)
            and row['credential_binding'] == row['binding_revision']
            and identity.from_row(row) is not None):
        return False
    if row['slot_id']:
        if row['egress_id'] and (
                not row['found_egress'] or row['egress_state'] != 'active'
                or not row['egress_url']):
            return False
        if row['client_profile_source'] == 'linux-chrome' and (
                row['client_egress_id'] != row['egress_id']):
            return False
    return True


def eligible(row, *, at=None):
    """Can this account be assigned a *new* sale?

    A mapping is only an intended target. New inventory requires the account's
    verified binding, a fresh observation and a runtime probe from the slot
    worker. The existing credentials path intentionally does not use these
    gates, so a transient runtime outage cannot stop current direct traffic.
    """
    at = clock.now() if at is None else at
    try:
        tiers = json.loads(row['slot_tiers'] or '[]')
    except (TypeError, ValueError):
        tiers = []
    snapshot_fresh = bool(row['last_synced_at']) and 0 <= at - int(row['last_synced_at']) < 3 * 300
    runtime_ready = bool(row['chrome_ready'])
    return (serviceable(row) and row['slot_state'] == 'ready'
        and bool(row['slot_id']) and bool(row['found_egress'])
        and row['egress_state'] == 'active' and bool(row['egress_url'])
        and snapshot_fresh and row['status'] == 'active'
        and row['schedulable'] and row['vm_status'] == 'running'
        and not row['last_error'] and runtime_ready
        and bool(row['approved_ip']) and row['approved_ip'] == row['observed_ip']
        and bool(row['approved_timezone']) and row['approved_timezone'] == row['observed_timezone']
        and row['slot_egress'] == row['egress_id']
        and row['client_egress_id'] == row['egress_id']
        and row['tier'] in tiers)


def serviceable_on(conn, account_id):
    """The credentials path: existing seats may keep using a direct legacy account."""
    row = conn.execute(SELECT + ' WHERE a.account_id=?', (account_id,)).fetchone()
    return row if row is not None and serviceable(row) else None


def get_on(conn, account_id, *, at=None):
    """The new-sale path: only a fully verified slot-backed account qualifies."""
    row = conn.execute(SELECT + ' WHERE a.account_id=?', (account_id,)).fetchone()
    return row if row is not None and eligible(row, at=at) else None


def inventory_on(conn):
    rows=conn.execute('''WITH occupied AS (
        SELECT account_id, vehicle FROM seat_bindings WHERE state IN ('active','retained')
        UNION ALL
        SELECT hold_account_id, seats FROM orders WHERE status='pending' AND hold_seat<>''
    ), occupancy AS (
        SELECT account_id, COUNT(*) AS occupants, MIN(NULLIF(vehicle,0)) AS cap
        FROM occupied GROUP BY account_id
    ) '''+SELECT.replace('SELECT a.*,','SELECT a.*, COALESCE(o.occupants,0) AS occupants, COALESCE(o.cap,0) AS cap,')+
        ''' LEFT JOIN occupancy o ON o.account_id=a.account_id
        WHERE a.status='active' AND a.exclusive_user IS NULL ORDER BY a.created_at,a.account_id''').fetchall()
    return [r for r in rows if eligible(r)]
