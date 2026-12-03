"""Explicit paid-fleet mapping batches. Reversible binding changes, never VM lifecycle."""
import json
import secrets

from . import accounts, audit, chrome_imports
from . import slot_observability as snapshots

SEED = chrome_imports.MAPPING

FIELDS = ('slot_id', 'slot_webchat_id', 'slot_webchat', 'slot_state', 'egress_id', 'client_egress_id')
ERRORS = {'account_missing', 'account_ambiguous', 'account_not_paid', 'slot_unavailable',
          'slot_missing', 'profile_owned', 'profile_busy', 'member_missing'}


def latest_on(conn):
    batch = conn.execute('SELECT * FROM slot_mapping_batches ORDER BY created_at DESC,rowid DESC LIMIT 1').fetchone()
    if not batch:
        return None
    rows = []
    for row in conn.execute('SELECT r.*,j.state probe_state,j.detail probe_error FROM slot_mapping_rows r '
                            'LEFT JOIN jobs j ON j.job_id=r.probe_job_id WHERE batch_id=? ORDER BY r.id', (batch['id'],)):
        item = dict(row)
        item['old'] = json.loads(item.pop('old_json'))
        item['new'] = json.loads(item.pop('new_json'))
        rows.append(item)
    return {**dict(batch), 'rows': rows}


def rebind_on(conn, aid, values, at):
    """Carry the current credential across an explicit mapping; never revive older cookies.

    Both revisions advance, fencing in-flight exports and rotating mirror Gates.
    The credential content/version remains intact (including persisted checkpoints).
    """
    conn.execute('UPDATE accounts SET ' + ','.join(k + '=?' for k in FIELDS) +
                 ',binding_revision=binding_revision+1,serving_revision=serving_revision+1,'
                 'revision=revision+1,updated_at=? WHERE account_id=?',
                 (*[values[k] for k in FIELDS], at, aid))
    conn.execute('UPDATE account_credentials SET binding_revision=(SELECT binding_revision FROM accounts WHERE account_id=?) '
                 'WHERE account_id=? AND binding_revision=(SELECT binding_revision-1 FROM accounts WHERE account_id=?) AND version=(SELECT MAX(version) FROM account_credentials WHERE account_id=?)', (aid, aid, aid, aid))
    conn.execute("UPDATE slot_jobs SET state='failed',detail='binding changed',finished_at=?,lease_until=0 "
                 "WHERE account_id=? AND kind='export' AND state IN ('queued','running')", (at, aid))
    conn.execute("INSERT INTO account_health(account_id,state,next_due_at) VALUES (?,'unchecked',?) "
                 "ON CONFLICT(account_id) DO UPDATE SET next_due_at=excluded.next_due_at", (aid, at))


def apply_on(conn, actor, at):
    """Prepare target rows; only the verified import commit switches a binding."""
    chrome_imports.expire_on(conn, at)
    batch = secrets.token_hex(16)
    conn.execute('INSERT INTO slot_mapping_batches VALUES (?,?,?)', (batch, actor, at))
    for prefix, (slot_id, member) in SEED.items():
        aid, old, revision, version, probe = '', {}, -1, 0, ''
        new = {'slot_id': slot_id, 'slot_webchat_id': member, 'slot_webchat': '',
               'slot_state': 'mapped', 'egress_id': None, 'client_egress_id': ''}
        error, state = '', 'pending'
        conn.execute('SAVEPOINT mapping_row')
        try:
            matches = conn.execute('SELECT * FROM accounts WHERE substr(account_id,1,8)=?', (prefix,)).fetchall()
            if len(matches) != 1:
                raise ValueError('account_missing' if not matches else 'account_ambiguous')
            row = matches[0]
            aid = row['account_id']
            old = {k: row[k] for k in (*FIELDS, "revision", "serving_revision", "binding_revision")}
            if row['status'] != 'active' or row['tier'] not in ('plus', 'pro') or row['purpose'] != 'paid':
                raise ValueError('account_not_paid')
            slot = snapshots.get_on(conn, slot_id, at)
            new.update(egress_id=slot['egress_id'], client_egress_id=slot['egress_id'])
            same = all(row[k] == new[k] for k in ('slot_id', 'slot_webchat_id', 'egress_id', 'client_egress_id'))
            # Idempotence does not depend on telemetry freshness: it changes no
            # routing or credentials and must not destroy working recovery data.
            if same:
                new, state = dict(old), 'unchanged'
            else:
                if slot['stale'] or slot['last_error'] or not slot['egress_id'] or slot['egress_state'] != 'active' or not slot['egress_scheme_ok'] or row['tier'] not in slot['tiers']:
                    raise ValueError('slot_unavailable')
                if member not in {m["id"] for m in slot["pool_members"]}:
                    raise ValueError('member_missing')
                chrome_imports.require_profile_on(conn, slot_id, member, aid)
                probe = snapshots.enqueue_on(conn, 'slot.probe', slot_id, actor, at)
            version = conn.execute('SELECT COALESCE(MAX(version),0) FROM account_credentials WHERE account_id=?', (aid,)).fetchone()[0]
            revision = row['binding_revision']
        except (ValueError, KeyError) as exc:
            conn.execute('ROLLBACK TO mapping_row')
            error = str(exc) if str(exc) in ERRORS else 'mapping_failed'
            state = 'failed'
        finally:
            conn.execute('RELEASE mapping_row')
        conn.execute('INSERT INTO slot_mapping_rows(batch_id,account_id,prefix,old_json,new_json,state,error,applied_revision,credential_version,probe_job_id) '
                     'VALUES (?,?,?,?,?,?,?,?,?,?)',
                     (batch, aid, prefix, json.dumps(old), json.dumps(new), state, error, revision, version, probe))
        audit.record_on(conn, actor, 'slot.mapping.row', aid or prefix, f'batch={batch} '+(error or state), at)
    audit.record_on(conn, actor, 'slot.mapping.apply', batch, 'prepared paid mappings', at)
    return batch


def undo_on(conn, batch, row_id, actor, at):
    row = conn.execute('SELECT * FROM slot_mapping_rows WHERE batch_id=? AND id=?', (batch, row_id)).fetchone()
    if not row or row['state'] not in ('applied', 'pending', 'unchanged'):
        raise ValueError('mapping_not_applied')
    account = accounts.get_on(conn, row['account_id'])
    new, old = json.loads(row['new_json']), json.loads(row['old_json'])
    if row['state'] in ('pending', 'unchanged'):
        new = old
    version = conn.execute('SELECT COALESCE(MAX(version),0) FROM account_credentials WHERE account_id=?', (row['account_id'],)).fetchone()[0]
    if account['binding_revision'] != row['applied_revision'] or version != row['credential_version'] or any(account[k] != new[k] for k in FIELDS):
        raise ValueError('mapping_changed')
    if old['slot_id'] and old['slot_webchat_id']:
        chrome_imports.require_profile_on(conn, old['slot_id'], old['slot_webchat_id'], row['account_id'])
    if row['state'] == 'applied':
        rebind_on(conn, row['account_id'], old, at)
    conn.execute("UPDATE slot_mapping_rows SET state='undone',undone_at=? WHERE id=?", (at, row_id))
    audit.record_on(conn, actor, 'slot.mapping.undo', row['account_id'], f'batch={batch} row={row_id}', at)
