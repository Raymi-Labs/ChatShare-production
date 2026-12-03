"""Explicit welfare/paid fleet partition with identity-wide guarded changes."""
from contextlib import closing
import time

from utils import store


def _accounts(conn):
    fields = ('account_id', 'token', 'real_email', 'refresh_info', 'plan_type', 'status', 'updated_at')
    return [dict(zip(fields, row)) for row in conn.execute('SELECT ' + ','.join(fields) + ' FROM accounts')]


def _siblings(conn, account_id):
    row = conn.execute('SELECT token FROM accounts WHERE account_id=?', (account_id,)).fetchone()
    if not row:
        return []
    tokens = store.sibling_account_tokens(conn, row[0])
    fields = ('account_id', 'token', 'real_email', 'refresh_info', 'plan_type', 'status', 'updated_at')
    return [dict(zip(fields, row)) for row in conn.execute(
        'SELECT ' + ','.join(fields) + ' FROM accounts WHERE token IN (' +
        ','.join('?' for _ in tokens) + ')', tokens)]


def purpose(conn, account_id):
    # A duplicate credential can never expose a welfare identity to paid supply.
    for row in _siblings(conn, account_id):
        flag = conn.execute('SELECT purpose FROM promotion_pool WHERE account_id=?', (row['account_id'],)).fetchone()
        if flag and flag[0] == 'benefits':
            return 'benefits'
    return 'paid'


def active_user_ids(conn, account_id, now):
    accounts = _siblings(conn, account_id)
    owners = set()
    for account in accounts:
        from gateway.history_continuity import paid_users_on_account
        owners.update(paid_users_on_account(conn, account['account_id'], now))
        for row in conn.execute('''SELECT c.user_id FROM promotion_rewards r
            JOIN promotion_claims c ON c.id=r.claim_id JOIN user_auth a ON a.user_id=c.user_id
            WHERE r.account_id=? AND r.status='active' AND r.expires_at>? AND a.status='active' ''', (account['account_id'], now)):
            owners.add(row[0])
        for row in conn.execute('''SELECT a.user_id FROM users u JOIN user_auth a ON a.seed=u.seed
            JOIN trial_windows w ON w.email=a.email AND w.seed=a.seed
            WHERE u.current_account=? AND a.status='active' AND w.expires_at>?''', (account['token'], now)):
            owners.add(row[0])
    # Four-hop trial entry stores its binding in chat_sessions, deliberately
    # leaving users.current_account untouched. Count identities, not devices.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_sessions'").fetchone():
        for account in accounts:
            for row in conn.execute("""SELECT a.user_id FROM chat_sessions c
                JOIN user_auth a ON a.user_id=c.user_id
                JOIN user_sessions d ON d.sid=c.sid AND d.email=a.email
                JOIN trial_grants g ON g.email=a.email AND g.seed=a.seed
                LEFT JOIN trial_windows w ON w.email=a.email AND w.seed=a.seed
                WHERE c.account_id=? AND c.entitlement_id='trial' AND a.status='active'
                AND c.pw_version=a.pw_version AND c.created_at<=? AND c.expires_at>?
                AND d.revoked_at IS NULL AND d.created_at<=? AND d.expires_at>?
                AND ((w.email IS NOT NULL AND (w.started_at IS NULL OR w.expires_at>?))
                    OR (w.email IS NULL AND g.total>g.used))
                AND NOT EXISTS(SELECT 1 FROM orders o WHERE o.email=a.email AND o.status='paid')
                AND NOT EXISTS(SELECT 1 FROM promotion_claims p WHERE p.user_id=a.user_id AND p.eligibility_group NOT LIKE 'referral:%')
                AND NOT EXISTS(SELECT 1 FROM newcomer_experience n WHERE n.user_id=a.user_id)""",
                (account['account_id'], now, now, now, now, now)):
                owners.add(row[0])
    return owners


def active_users(conn, account_id, now):
    return len(active_user_ids(conn, account_id, now))


def candidates(conn, tier, now):
    rows = [a for a in store.dedupe_accounts(_accounts(conn))
            if a['plan_type'] == tier and purpose(conn, a['account_id']) == 'benefits']
    rows.sort(key=lambda a: (active_users(conn, a['account_id'], now), a['account_id']))
    return [(a['account_id'], a['token']) for a in rows]


def choose(conn, tier, seed, now):
    from utils.seed_lifecycle import _candidate_denial
    return next((aid for aid, token in candidates(conn, tier, now)
                 if not _candidate_denial(conn, token, tier, seed, 0, 'shared', now, trial=True)), None)


def _validate_change(conn, account_id, purpose, ts):
    from utils.promotions import PromotionError
    from utils.seed_lifecycle import _account_occupancy, _account_has_open_trial
    if purpose not in ('paid', 'benefits'):
        raise PromotionError('invalid_purpose', '账号用途必须为正式或福利。')
    rows = _siblings(conn, account_id)
    if not rows or any(a['plan_type'] not in ('plus', 'pro') for a in rows):
        raise PromotionError('invalid_account', '只能调整Plus或Pro账号用途。')
    current = globals()['purpose'](conn, account_id)
    if current == purpose:
        return rows, current
    for a in rows:
        if conn.execute("SELECT 1 FROM usage_details WHERE account_id=? AND outcome='processing'", (a['account_id'],)).fetchone():
            raise PromotionError('execution_in_progress', '账号仍有在途对话，暂不能切换。')
        if conn.execute('SELECT 1 FROM experience_tasks WHERE account_id=? AND depends_on_account=1', (a['account_id'],)).fetchone():
            raise PromotionError('execution_in_progress', '账号仍有在途任务，暂不能切换。')
        if conn.execute('SELECT 1 FROM credential_leases WHERE account_id=? AND expires_at>?', (a['account_id'], ts)).fetchone():
            raise PromotionError('execution_in_progress', '账号正在执行任务，暂不能切换。')
        if purpose == 'benefits' and _account_occupancy(conn, a['token'], '', ts)[0]:
            raise PromotionError('formal_occupancy', '账号有正式使用、保留席位或待付款占位。')
        grant = conn.execute("SELECT 1 FROM promotion_rewards WHERE account_id=? AND status='active' AND expires_at>?",
                             (a['account_id'], ts)).fetchone()
        if purpose == 'paid' and (grant or active_users(conn, a['account_id'], ts) or _account_has_open_trial(conn, a['token'])):
            raise PromotionError('benefits_occupancy', '账号仍有福利权益或在途任务，请先停止新增并等待结束。')
    return rows, current


def set_purpose(account_id, purpose, now=None, *, expected_purpose=None):
    from utils.promotions import PromotionError
    from utils.seed_lifecycle import _account_occupancy, _account_has_open_trial
    import utils.antiban
    if purpose not in ('paid', 'benefits'):
        raise PromotionError('invalid_purpose', '账号用途必须为正式或福利。')
    ts = int(time.time()) if now is None else int(now)
    with store._WRITE_LOCK, closing(store._connect()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        rows, current = _validate_change(conn, account_id, purpose, ts)
        if expected_purpose is not None and current != expected_purpose:
            raise PromotionError('purpose_changed', '用途已变化，请重新预览。')
        if current == purpose:
            return {'account_id': account_id, 'purpose': purpose}
        for a in rows:
            conn.execute('INSERT INTO promotion_pool VALUES(?,?,?) ON CONFLICT(account_id) DO UPDATE SET purpose=excluded.purpose,updated_at=excluded.updated_at', (a['account_id'], purpose, ts))
            conn.execute('INSERT INTO promotion_pool_audit(account_id,old_purpose,purpose,created_at) VALUES(?,?,?,?)', (a['account_id'], current, purpose, ts))
        return {'account_id': account_id, 'purpose': purpose}


def list_accounts(now=None):
    ts = int(time.time()) if now is None else int(now)
    with closing(store._connect()) as conn:
        return [dict(account_id=a['account_id'], tier=a['plan_type'], plan_type=a['plan_type'],
                     status=a['status'], purpose=purpose(conn, a['account_id']),
                     active_users=active_users(conn, a['account_id'], ts))
                for a in store.dedupe_accounts(_accounts(conn)) if a['plan_type'] in ('plus', 'pro')]
