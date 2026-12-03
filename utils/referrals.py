"""Single-level referrals: immutable registration links and durable reward evidence.

record_success is an internal trusted-transport seam, never a browser API.
Success evidence and the award commit together; admin retry can only replay it.
"""
from contextlib import closing
import json
import secrets
import uuid

from utils import store, promotions as p

DEFAULTS = dict(enabled=True, invitee_hours=24, inviter_hours=6, tier='plus',
                activation_days=7, max_rewards_per_user=None, version=1)


def migrate(conn):
    for sql in (
        'CREATE TABLE IF NOT EXISTS referral_codes(user_id TEXT PRIMARY KEY,code TEXT NOT NULL UNIQUE)',
        '''CREATE TABLE IF NOT EXISTS referrals(id TEXT PRIMARY KEY,inviter_id TEXT NOT NULL,
        invitee_id TEXT NOT NULL UNIQUE,created_at INTEGER NOT NULL,rules_json TEXT NOT NULL,
        verified_at INTEGER,qualified_at INTEGER,reward_id TEXT,status TEXT NOT NULL DEFAULT 'unverified')''',
        '''CREATE TABLE IF NOT EXISTS referral_success(event_id TEXT PRIMARY KEY,user_id TEXT NOT NULL,
        created_at INTEGER NOT NULL)''',
        '''CREATE TABLE IF NOT EXISTS referral_audit(id INTEGER PRIMARY KEY,actor TEXT NOT NULL,
        action TEXT NOT NULL,payload TEXT NOT NULL,created_at INTEGER NOT NULL)''',
        '''CREATE TABLE IF NOT EXISTS newcomer_experience(user_id TEXT NOT NULL,tier TEXT NOT NULL,
        total_seconds INTEGER NOT NULL,used_seconds INTEGER NOT NULL,PRIMARY KEY(user_id,tier))''',
    ):
        conn.execute(sql)


def _settings(conn):
    row = conn.execute("SELECT value FROM meta WHERE key='referral.rules'").fetchone()
    return {**DEFAULTS, **(json.loads(row[0]) if row else {})}


def settings():
    with closing(store._connect()) as conn:
        return _settings(conn)


def configure(values, actor, now=None):
    if not isinstance(values, dict) or set(values) - (set(DEFAULTS) - {'version'}):
        raise ValueError('邀请规则字段无效。')
    with p._write() as conn:
        rules = {**_settings(conn), **values}
        if type(rules['enabled']) is not bool or rules['tier'] not in ('plus', 'pro'):
            raise ValueError('邀请开关或档位无效。')
        for key, upper in [('invitee_hours', 8760), ('inviter_hours', 8760), ('activation_days', 365)]:
            if type(rules[key]) is not int or not 1 <= rules[key] <= upper:
                raise ValueError('邀请时长须为有效正整数。')
        cap = rules['max_rewards_per_user']
        if cap is not None and (type(cap) is not int or not 1 <= cap <= 1000000):
            raise ValueError('奖励上限无效。')
        rules['version'] += 1
        conn.execute("INSERT INTO meta VALUES('referral.rules',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(rules),))
        _audit(conn, actor, 'configure', rules, p._now(now))
        return rules


def _audit(conn, actor, action, payload, now):
    if not isinstance(actor, str) or not actor.strip():
        raise ValueError('缺少操作人。')
    conn.execute('INSERT INTO referral_audit(actor,action,payload,created_at) VALUES(?,?,?,?)',
                 (actor, action, json.dumps(payload, ensure_ascii=False), now))


def _code(conn, user):
    row = conn.execute('SELECT code FROM referral_codes WHERE user_id=?', (user['user_id'],)).fetchone()
    if row:
        return row[0]
    code = 'F' + secrets.token_hex(6).upper()
    conn.execute('INSERT INTO referral_codes VALUES(?,?)', (user['user_id'], code))
    return code


def code_for(email):
    with p._write() as conn:
        return _code(conn, p._user(conn, email, active=True))


def preview(code):
    with closing(store._connect()) as conn:
        rules = _settings(conn)
        code = str(code or '').strip().upper()
        valid = bool(rules['enabled'] and conn.execute('''SELECT 1 FROM referral_codes c JOIN user_auth u
            ON u.user_id=c.user_id WHERE c.code=? AND u.status='active' ''', (code,)).fetchone())
        return dict(valid=valid, code=code, rules=rules,
                    message='好友邀请已识别，验证邮箱后领取体验。' if valid else '好友邀请码无效，不影响正常注册。')


def bind(conn, email, code, now):
    """Only called inside the new-user INSERT transaction."""
    rules = _settings(conn)
    user = p._user(conn, email)
    owner = p._one(conn, '''SELECT u.user_id FROM referral_codes c JOIN user_auth u ON u.user_id=c.user_id
        WHERE c.code=? AND u.status='active' ''', (str(code or '').strip().upper(),))
    if not rules['enabled'] or not owner or owner['user_id'] == user['user_id']:
        return
    conn.execute('INSERT INTO referrals(id,inviter_id,invitee_id,created_at,rules_json) VALUES(?,?,?,?,?)',
                 (uuid.uuid4().hex, owner['user_id'], user['user_id'], now, json.dumps(rules)))
    _verified(conn, user, now)


def _claim(conn, uid, rules, now):
    cid = 'referral-rewards'
    prules = {**p.DEFAULT_RULES, 'checkin_enabled': False, 'first_purchase_enabled': False,
              'activation_days': rules['activation_days']}
    conn.execute('''INSERT OR IGNORE INTO promotion_campaigns
        (id,name,code,status,starts_at,ends_at,created_at,rules_json,eligibility_group,audience,public,source)
        VALUES(?,?,?,'paused',0,253402300799,?,?,?,'all',0,'referral')''',
        (cid, '好友邀请奖励', '__INTERNAL_REFERRAL__', now, json.dumps(prules), 'referral'))
    # Version-specific containers protect activation-grace snapshots too.
    group = 'referral:' + str(rules['version'])
    claim = p._configured(p._one(conn, 'SELECT * FROM promotion_claims WHERE user_id=? AND eligibility_group=?', (uid, group)))
    if not claim:
        claim_id = uuid.uuid4().hex
        conn.execute('''INSERT INTO promotion_claims(id,user_id,campaign_id,redeemed_at,activation_deadline,
            rules_json,eligibility_group,audience) VALUES(?,?,?,?,?,?,?,'all')''',
            (claim_id, uid, cid, now, now + rules['activation_days'] * p.DAY, json.dumps(prules), group))
        claim = p._configured(p._one(conn, 'SELECT * FROM promotion_claims WHERE id=?', (claim_id,)))
    return claim


def _verified(conn, user, now):
    row = p._one(conn, 'SELECT * FROM referrals WHERE invitee_id=?', (user['user_id'],))
    if user['status'] != 'active' or not row or row['verified_at'] is not None:
        return
    rules = json.loads(row['rules_json'])
    claim = _claim(conn, user['user_id'], rules, now)
    seconds = p.newcomer_upgrade(conn, user, rules['tier'], rules['invitee_hours'] * 3600, now)
    if seconds:
        p._reward(conn, claim, rules['tier'], seconds, 'referral_invitee', now)
    conn.execute("UPDATE referrals SET verified_at=?,status='waiting_success' WHERE id=?", (now, row['id']))
    p.reconcile_paid(conn, user['email'], now)


def verified(email, now=None):
    with p._write() as conn:
        user = p._user(conn, email)
        _verified(conn, user, p._now(now))


def _success(conn, email, event_id, now):
    user = p._user(conn, email)
    if user['status'] != 'active':
        return False
    relation = p._one(conn, 'SELECT * FROM referrals WHERE invitee_id=?', (user['user_id'],))
    if not relation:
        return False
    previous = conn.execute('SELECT user_id FROM referral_success WHERE event_id=?', (event_id,)).fetchone()
    if previous and previous[0] != user['user_id']:
        raise ValueError('成功事件归属冲突。')
    conn.execute('INSERT OR IGNORE INTO referral_success VALUES(?,?,?)', (event_id, user['user_id'], now))
    _verified(conn, user, now)
    if relation['qualified_at'] is not None:
        return False
    rules = json.loads(relation['rules_json'])
    count = conn.execute('SELECT COUNT(*) FROM referrals WHERE inviter_id=? AND reward_id IS NOT NULL', (relation['inviter_id'],)).fetchone()[0]
    owner = p._one(conn, 'SELECT user_id,email,status FROM user_auth WHERE user_id=?', (relation['inviter_id'],))
    if not owner or owner['status'] != 'active':
        conn.execute("UPDATE referrals SET status='retryable' WHERE id=?", (relation['id'],))
        return False
    rid = None
    cap = rules['max_rewards_per_user']
    if cap is None or count < cap:
        claim = _claim(conn, owner['user_id'], rules, now)
        rid = p._reward(conn, claim, rules['tier'], rules['inviter_hours'] * 3600, 'referral_inviter', now)
        p.reconcile_paid(conn, owner['email'], now)
    conn.execute('UPDATE referrals SET qualified_at=?,reward_id=?,status=? WHERE id=?',
                 (now, rid, 'rewarded' if rid else 'capped', relation['id']))
    return bool(rid)


def record_success(email, event_id, now=None):
    if not isinstance(event_id, str) or not event_id.strip() or len(event_id) > 512:
        raise ValueError('成功事件标识无效。')
    with p._write() as conn:
        return _success(conn, email, event_id, p._now(now))


def retry(referral_id, actor, reason, now=None):
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000:
        raise ValueError('请填写重试原因。')
    ts = p._now(now)
    with p._write() as conn:
        row = p._one(conn, '''SELECT r.*,u.email FROM referrals r JOIN user_auth u ON u.user_id=r.invitee_id WHERE r.id=?''', (referral_id,))
        if not row:
            raise ValueError('邀请记录不存在。')
        evidence = conn.execute('SELECT event_id FROM referral_success WHERE user_id=? ORDER BY created_at LIMIT 1', (row['invitee_id'],)).fetchone()
        if not evidence:
            raise ValueError('没有完整成功体验证据，不能补发奖励。')
        result = _success(conn, row['email'], evidence[0], ts)
        _audit(conn, actor, 'retry', {'id': referral_id, 'reason': reason, 'awarded': result}, ts)
        return result


def _records(conn, where='', args=(), admin=False):
    rows = p._rows(conn, '''SELECT r.*,i.email AS inviter_email,u.email AS friend_email FROM referrals r
        JOIN user_auth i ON i.user_id=r.inviter_id JOIN user_auth u ON u.user_id=r.invitee_id ''' + where + ' ORDER BY r.created_at DESC,r.id', args)
    results = []
    messages = dict(unverified='等待邮箱验证', waiting_success='等待首次成功体验', rewarded='奖励已到账', capped='已达奖励上限', retryable='待重试')
    for row in rows:
        rules = json.loads(row['rules_json'])
        item = dict(id=row['id'], friend_label=row['friend_email'][:1] + '***', created_at=row['created_at'],
                    status=row['status'], reward_seconds=rules['inviter_hours'] * 3600 if row['reward_id'] else 0,
                    tier=rules['tier'], message=messages[row['status']], qualified_at=row['qualified_at'])
        if admin:
            item.update(inviter_email=row['inviter_email'], friend_email=row['friend_email'], invitee_email=row['friend_email'], rules=rules,
                        retryable=row['status'] == 'retryable')
        results.append(item)
    return results


def _stats(records):
    return dict(invited=len(records), qualified=sum(r['qualified_at'] is not None for r in records),
                plus_seconds=sum(r['reward_seconds'] for r in records if r['tier']=='plus'),
                pro_seconds=sum(r['reward_seconds'] for r in records if r['tier']=='pro'))


def state(email, now=None):
    with p._write() as conn:
        user = p._user(conn, email)
        _verified(conn, user, p._now(now))
        rules = _settings(conn)
        records = _records(conn, 'WHERE r.inviter_id=?', (user['user_id'],))
        relationship = p._one(conn, 'SELECT id,status,created_at FROM referrals WHERE invitee_id=?', (user['user_id'],))
        return dict(code=_code(conn, user) if user['status']=='active' else '', enabled=rules['enabled'], rules=rules,
                    stats=_stats(records), records=records, inviter=relationship)


def admin_state(query='', status='', now=None):
    if status and status not in ('unverified','waiting_success','rewarded','capped','retryable'):
        raise ValueError('邀请状态无效。')
    clauses, args = [], []
    if query:
        clauses.append('(i.email LIKE ? OR u.email LIKE ? OR r.id=?)')
        args.extend(['%' + query[:320] + '%'] * 2 + [query])
    if status:
        clauses.append('r.status=?')
        args.append(status)
    with closing(store._connect()) as conn:
        records = _records(conn, 'WHERE ' + ' AND '.join(clauses) if clauses else '', args, admin=True)
        audit = p._rows(conn, 'SELECT created_at,actor,action,payload FROM referral_audit ORDER BY id DESC LIMIT 100')
        for item in audit:
            item['reason'] = json.loads(item.pop('payload')).get('reason', '')
        return dict(rules=_settings(conn), records=records, stats=_stats(records), audit=audit)
