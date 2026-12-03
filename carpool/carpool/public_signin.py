"""Verify a short-lived commercial assertion and issue a separate public session."""
import hashlib
import hmac
import re
import secrets
from urllib.parse import urlsplit

from . import public_benefit as pb

COOKIE = '__Host-cs_public_login'
STATE_COOKIE = '__Host-cs_public_state'
SESSION_SECONDS = 86400
TOKEN = re.compile(r'[A-Za-z0-9_-]{43}')
SUBJECT = re.compile(r'[A-Za-z0-9_-]{1,80}')
SIGNATURE = re.compile(r'[0-9a-f]{64}')


def check_config(origin, commercial, key):
    def https_origin(value):
        u = urlsplit(value)
        return (u.scheme == 'https' and u.hostname and not u.username and not u.password
                and value == 'https://' + u.netloc)

    if (not https_origin(origin) or not https_origin(commercial)
            or commercial == origin or len(key.encode()) < 32):
        raise ValueError('invalid public sign-in configuration')


def check_assertion(fields, cookie, origin, key, at):
    state, subject, expiry, signature = (fields.get(k, '') for k in ('state','subject','expires','signature'))
    if not all(isinstance(x, str) for x in (state, subject, expiry, signature)):
        return None
    if (not TOKEN.fullmatch(state) or not TOKEN.fullmatch(cookie) or not hmac.compare_digest(state, cookie)
            or not SUBJECT.fullmatch(subject) or not re.fullmatch(r'[0-9]{1,12}', expiry)
            or not SIGNATURE.fullmatch(signature) or not at < int(expiry) <= at+120):
        return None
    registered=fields.get('registered')
    if registered is not None and (not re.fullmatch(r'[0-9]{1,12}',registered) or not 0<int(registered)<=at):
        return None
    message = f'chatshare-public-signin:v1\n{origin}\n{state}\n{subject}\n{expiry}'
    if registered is not None:
        message=message.replace('signin:v1','signin:v2',1)+'\n'+registered
    expected = hmac.new(key.encode(), message.encode(), hashlib.sha256).hexdigest()
    return (state, subject, int(expiry), int(registered) if registered else None) if hmac.compare_digest(expected, signature) else None


def establish_on(conn, state, subject, expiry, registered, at):
    if conn.execute('SELECT 1 FROM pb_signin_bans WHERE subject=?',(subject,)).fetchone():
        return None
    if not conn.execute('INSERT OR IGNORE INTO pb_signin_used_states VALUES (?,?)',
                        (pb._digest(state),expiry)).rowcount:
        return None
    row=conn.execute('SELECT visitor_token FROM pb_signin_accounts WHERE subject=?',(subject,)).fetchone()
    if row:
        visitor=row[0]
    else:
        visitor=pb.create_visitor_on(conn,at)
        conn.execute('INSERT INTO pb_signin_accounts VALUES (?,?,?)',(subject,visitor,pb._digest(visitor)))
    session=secrets.token_urlsafe(32)
    if registered is not None:
        conn.execute("""INSERT INTO pb_quota_profiles(visitor_hash,registered_at) VALUES (?,?)
            ON CONFLICT(visitor_hash) DO UPDATE SET registered_at=excluded.registered_at""",(pb._digest(visitor),registered))
    conn.execute('INSERT INTO pb_signin_sessions VALUES (?,?,?)',(pb._digest(session),pb._digest(visitor),at+SESSION_SECONDS))
    return session


def ban_on(conn, subject, actor, reference, reason, at):
    from .db import queue_audit
    inserted=conn.execute('INSERT OR IGNORE INTO pb_signin_bans VALUES (?,?)',(subject,at)).rowcount
    if inserted:
        queue_audit(conn,actor=actor,action='admin.action',object_type='subject',object_id=subject,
                    detail={'operation_id':reference,'operation':'public.user.ban','reason':reason},at=at)
    visitor=conn.execute('SELECT visitor_hash FROM pb_signin_accounts WHERE subject=?',(subject,)).fetchone()
    if not visitor:
        return 0
    conn.execute('DELETE FROM pb_signin_sessions WHERE visitor_hash=?',(visitor[0],))
    leases=conn.execute('SELECT lease_id FROM pb_leases WHERE visitor_hash=? AND released_at IS NULL',(visitor[0],)).fetchall()
    for (lease,) in leases:
        conn.execute("UPDATE pb_leases SET released_at=?,release_reason='admin_maintenance' WHERE lease_id=?",(at,lease))
        for (task,) in conn.execute("SELECT task_id FROM pb_tasks WHERE lease_id=? AND state='running'",(lease,)).fetchall():
            pb.finish_task_on(conn,lease,task,'cancelled',at)
            queue_audit(conn,actor=actor,action='admin.action',object_type='task',object_id=task,
                        detail={'operation_id':reference,'operation':'public.task.cancel','reason':'user_banned','upstream_terminal':'unknown'},at=at)
        conn.execute("UPDATE pb_task_recovery SET outcome='admin_cancelled',released_at=?,reason='unproven' "
                     "WHERE task_id IN (SELECT task_id FROM pb_tasks WHERE lease_id=?) AND released_at IS NULL",(at,lease))
        queue_audit(conn,actor=actor,action='seat.released',object_type='lease',object_id=lease,
                    detail={'operation_id':reference,'reason':'user_banned'},at=at)
    return len(leases)


def resolve_on(conn, session, at):
    if not TOKEN.fullmatch(session):return None
    row=conn.execute('SELECT a.visitor_token FROM pb_signin_sessions s JOIN pb_signin_accounts a USING(visitor_hash) '
                     'WHERE s.session_hash=? AND s.expires_at>?',(pb._digest(session),at)).fetchone()
    return row[0] if row else None


def allows_ticket_on(conn,ticket,at):
    return conn.execute('SELECT 1 FROM pb_signin_tickets t JOIN pb_signin_sessions s USING(session_hash) '
                        'WHERE t.ticket_hash=? AND s.expires_at>? LIMIT 1',(pb._digest(ticket),at)).fetchone() is not None


def sweep_on(conn,at):
    conn.execute('DELETE FROM pb_signin_used_states WHERE expires_at<=?',(at,))
    conn.execute('DELETE FROM pb_signin_sessions WHERE expires_at<=?',(at,))
    conn.execute("UPDATE pb_leases SET released_at=?,release_reason='signin_required' "
                 "WHERE released_at IS NULL AND NOT EXISTS (SELECT 1 FROM pb_signin_sessions s WHERE s.visitor_hash=pb_leases.visitor_hash) "
                 "AND NOT EXISTS (SELECT 1 FROM pb_tasks t WHERE t.lease_id=pb_leases.lease_id AND t.state='running')",(at,))
