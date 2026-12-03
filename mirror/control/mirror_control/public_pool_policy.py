"""Account-level serving site; activation switches the full pool atomically."""

from .capacity import PUBLIC_SEATS_CAPACITY as PUBLIC_CAPACITY


def active_on(conn):
    return conn.execute('SELECT 1 FROM serving_site_activation WHERE singleton=1').fetchone() is not None


def sites_on(conn):
    return dict(conn.execute('SELECT account_id,site FROM account_serving_sites'))


def commercial_ids_on(conn):
    if not active_on(conn):
        return None
    return {r[0] for r in conn.execute("SELECT account_id FROM account_serving_sites WHERE site='commercial'")}


def reserve_on(conn):
    from .capacity import DEFAULT_RESERVE
    return 0 if active_on(conn) else DEFAULT_RESERVE


def _validate_public_on(conn, account_id, at):
    from . import commerce, pool_store, serviceability

    row = serviceability.get_on(conn, account_id, at=at)
    if row is None or row['tier'] not in ('free', 'plus', 'pro'):
        raise ValueError('public_account_not_ready')
    # Control-side pb_leases predates access_grants; legacy bindings must
    # also prevent an account with potentially private history going public.
    if conn.execute('SELECT 1 FROM pb_leases WHERE account_id=? LIMIT 1',
                    (account_id,)).fetchone():
        raise ValueError('public_account_has_commercial_history')
    if (commerce.occupied_on(conn, account_id, at)
            != pool_store.public_occupied_on(conn, account_id, at)
            or commerce.tasks_pending_on(conn, account_id)):
        raise ValueError('public_account_has_other_occupancy')
    row_site = conn.execute(
        'SELECT public_seats FROM account_serving_sites WHERE account_id=?', (account_id,)
    ).fetchone()
    seat_cap = row_site['public_seats'] if row_site else PUBLIC_CAPACITY
    if pool_store.public_occupied_on(conn, account_id, at) > seat_cap:
        raise ValueError('public_account_over_capacity')


def set_site_on(conn, account_id, site, at):
    from . import commerce, pool_store

    if site not in ('public', 'commercial'):
        raise ValueError('invalid_serving_site')
    row = conn.execute('SELECT tier,status FROM accounts WHERE account_id=?', (account_id,)).fetchone()
    if row is None or row['status'] != 'active' or row['tier'] not in ('free', 'plus', 'pro'):
        raise ValueError('account_not_assignable')
    current = sites_on(conn).get(account_id)
    if current == site:
        return
    if site == 'public':
        _validate_public_on(conn, account_id, at)
    elif current == 'public' and (pool_store.public_occupied_on(conn, account_id, at)
                                  or commerce.tasks_pending_on(conn, account_id)):
        raise ValueError('public_account_in_use')
    conn.execute('INSERT INTO account_serving_sites(account_id,site,configured_at) VALUES (?,?,?)'
                 ' ON CONFLICT(account_id) DO UPDATE SET site=excluded.site,configured_at=excluded.configured_at',
                 (account_id, site, at))
    conn.execute('UPDATE accounts SET revision=revision+1,updated_at=? WHERE account_id=?', (at, account_id))


def activate_on(conn, at, *, ignore_off_terminal=False):
    from . import commerce, pool_store

    if active_on(conn):
        return
    assigned = sites_on(conn)
    if not {'public', 'commercial'}.issubset(assigned.values()):
        raise ValueError('serving_sites_incomplete')
    for aid, state in conn.execute('SELECT account_id,status FROM accounts'):
        site = assigned.get(aid)
        pending = commerce.tasks_pending_on(conn, aid) if site not in ('commercial','public') else False
        if pending and ignore_off_terminal and state=='off':
            pending = bool(conn.execute("SELECT 1 FROM pb_tasks JOIN pb_leases USING(lease_id)"
                " WHERE account_id=? AND state='running' LIMIT 1",(aid,)).fetchone())
        if site and state != 'active':
            raise ValueError('serving_account_not_active')
        if site == 'public':
            _validate_public_on(conn, aid, at)
        elif site != 'commercial' and (
            commerce.occupied_on(conn, aid, at) > pool_store.public_occupied_on(conn, aid, at)
            or pending
        ):
            raise ValueError('unassigned_commercial_account_in_use')
    conn.execute('INSERT INTO serving_site_activation VALUES (1,?)', (at,))
