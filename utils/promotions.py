"""Durable campaign, check-in and reward ledger, separate from formal seats."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
import secrets
import json
import re
from urllib.parse import urlsplit
import time
import uuid

from utils import store

DAY = 86400
EIDS = {'promotion-plus': 'plus', 'promotion-pro': 'pro'}
DEFAULT_RULES = {
    'welcome_tier': 'plus', 'welcome_hours': 168, 'activation_days': 7,
    'checkin_enabled': True, 'checkin_days': 14, 'checkin_limit': 7,
    'checkin_hours': 2, 'milestones': {'3': 6, '7': 24},
    'first_purchase_enabled': True, 'first_purchase_days': 30,
}


def _rules(value=None):
    if value is None:
        value = {}
    if not isinstance(value, dict) or set(value) - set(DEFAULT_RULES):
        raise PromotionError('invalid_rules', '活动规则包含未知或无效字段。')
    result = {**DEFAULT_RULES, **value}
    result['milestones'] = dict(result['milestones']) if isinstance(result['milestones'], dict) else result['milestones']
    if result['welcome_tier'] not in ('plus', 'pro'):
        raise PromotionError('invalid_rules', '欢迎奖励档位无效。')
    for key in ('checkin_enabled', 'first_purchase_enabled'):
        if type(result[key]) is not bool:
            raise PromotionError('invalid_rules', '活动开关必须为布尔值。')
    for key in ('welcome_hours', 'activation_days', 'checkin_days', 'checkin_limit', 'checkin_hours', 'first_purchase_days'):
        upper = 8760 if key.endswith('_hours') else 365
        if type(result[key]) is not int or not 1 <= result[key] <= upper:
            raise PromotionError('invalid_rules', '活动时长和次数必须为范围内的整数。')
    milestones = result['milestones']
    if not isinstance(milestones, dict) or len(milestones) > 365:
        raise PromotionError('invalid_rules', '签到里程碑无效。')
    for count, hours in milestones.items():
        if (not isinstance(count, str) or not re.fullmatch(r'[1-9][0-9]{0,2}', count)
                or int(count) > 365 or type(hours) is not int or not 1 <= hours <= 8760):
            raise PromotionError('invalid_rules', '签到里程碑无效。')
    return result


def _configured(row):
    if row is None:
        return None
    row = dict(row)
    row['rules'] = _rules(json.loads(row.pop('rules_json')))
    if 'public' in row:
        row['public'] = bool(row['public'])
    return row


class PromotionError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class Mount:
    account_id: str
    generation: int
    expires_at: int


def migrate(conn):
    # Keep table replacement atomic even when invoked outside store.init_db.
    conn.execute('SAVEPOINT promotion_migration')
    try:
        _migrate(conn)
    except Exception:
        conn.execute('ROLLBACK TO SAVEPOINT promotion_migration')
        conn.execute('RELEASE SAVEPOINT promotion_migration')
        raise
    conn.execute('RELEASE SAVEPOINT promotion_migration')


def _migrate(conn):
    statements = (
        '''CREATE TABLE IF NOT EXISTS promotion_campaigns (
            id TEXT PRIMARY KEY,name TEXT NOT NULL,code TEXT UNIQUE NOT NULL,
            status TEXT NOT NULL,starts_at INTEGER NOT NULL,ends_at INTEGER NOT NULL,
            max_claims INTEGER,created_at INTEGER NOT NULL)''',
        '''CREATE TABLE IF NOT EXISTS promotion_claims (
            id TEXT PRIMARY KEY,user_id TEXT NOT NULL,campaign_id TEXT NOT NULL,
            redeemed_at INTEGER NOT NULL,started_at INTEGER,activation_deadline INTEGER NOT NULL,
            checkin_deadline INTEGER)''',
        '''CREATE TABLE IF NOT EXISTS promotion_rewards (
            id TEXT PRIMARY KEY,claim_id TEXT NOT NULL,tier TEXT NOT NULL,kind TEXT NOT NULL,
            seconds INTEGER NOT NULL,remaining_seconds INTEGER NOT NULL,created_at INTEGER NOT NULL,
            activate_before INTEGER NOT NULL,started_at INTEGER,expires_at INTEGER,
            status TEXT NOT NULL,account_id TEXT,generation INTEGER NOT NULL DEFAULT 1)''',
        '''CREATE TABLE IF NOT EXISTS promotion_signins (
            claim_id TEXT NOT NULL,date TEXT NOT NULL,created_at INTEGER NOT NULL,
            PRIMARY KEY(claim_id,date))''',
        '''CREATE TABLE IF NOT EXISTS promotion_purchase_bonuses (
            order_id TEXT PRIMARY KEY,claim_id TEXT NOT NULL,seconds INTEGER NOT NULL,
            created_at INTEGER NOT NULL)''',
        '''CREATE TABLE IF NOT EXISTS promotion_pool (
            account_id TEXT PRIMARY KEY,purpose TEXT NOT NULL,updated_at INTEGER NOT NULL)''',
        '''CREATE TABLE IF NOT EXISTS promotion_pool_audit (
            id INTEGER PRIMARY KEY,account_id TEXT NOT NULL,old_purpose TEXT NOT NULL,
            purpose TEXT NOT NULL,created_at INTEGER NOT NULL)''',
    )
    for sql in statements:
        conn.execute(sql)
    if 'activated_at' not in {row[1] for row in conn.execute('PRAGMA table_info(promotion_rewards)')}:
        conn.execute('ALTER TABLE promotion_rewards ADD COLUMN activated_at INTEGER')
        conn.execute("UPDATE promotion_rewards SET activated_at=started_at WHERE started_at IS NOT NULL")

    additions = {
        'promotion_campaigns': {
            'source': "TEXT NOT NULL DEFAULT 'campaign'",
            'rules_json': "TEXT NOT NULL DEFAULT '{}'",
            'eligibility_group': "TEXT NOT NULL DEFAULT 'newcomer'",
            'audience': "TEXT NOT NULL DEFAULT 'never_paid'",
            'public': 'INTEGER NOT NULL DEFAULT 1',
            'source_label': "TEXT NOT NULL DEFAULT ''",
            'source_url': "TEXT NOT NULL DEFAULT ''",
        },
        'promotion_claims': {
            'rules_json': "TEXT NOT NULL DEFAULT '{}'",
            'eligibility_group': "TEXT NOT NULL DEFAULT 'newcomer'",
            'audience': "TEXT NOT NULL DEFAULT 'never_paid'",
        },
    }
    for table, columns in additions.items():
        existing = {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
        for column, definition in columns.items():
            if column not in existing:
                conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {definition}')
    # SQLite cannot drop the old inline UNIQUE(user_id). Preserve all ledger IDs
    # and timestamps while replacing only this table's obsolete constraint.
    unique_user = any(
        index[2] and [r[2] for r in conn.execute(f'PRAGMA index_info("{index[1]}")')] == ['user_id']
        for index in conn.execute('PRAGMA index_list(promotion_claims)').fetchall()
    )
    if unique_user:
        conn.execute("""CREATE TABLE promotion_claims_migrating (
            id TEXT PRIMARY KEY,user_id TEXT NOT NULL,campaign_id TEXT NOT NULL,
            redeemed_at INTEGER NOT NULL,started_at INTEGER,activation_deadline INTEGER NOT NULL,
            checkin_deadline INTEGER,rules_json TEXT NOT NULL DEFAULT '{}',
            eligibility_group TEXT NOT NULL DEFAULT 'newcomer',
            audience TEXT NOT NULL DEFAULT 'never_paid')""")
        fields = 'id,user_id,campaign_id,redeemed_at,started_at,activation_deadline,checkin_deadline,rules_json,eligibility_group,audience'
        conn.execute(f'INSERT INTO promotion_claims_migrating ({fields}) SELECT {fields} FROM promotion_claims ORDER BY rowid')
        conn.execute('DROP TABLE promotion_claims')
        conn.execute('ALTER TABLE promotion_claims_migrating RENAME TO promotion_claims')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS promotion_claims_user_group ON promotion_claims(user_id,eligibility_group)')
    # Store full snapshots once, so later defaults cannot reinterpret old claims.
    defaults = json.dumps(DEFAULT_RULES, sort_keys=True)
    conn.execute("UPDATE promotion_campaigns SET rules_json=? WHERE rules_json='{}'", (defaults,))
    conn.execute("UPDATE promotion_claims SET rules_json=? WHERE rules_json='{}'", (defaults,))


def _now(now):
    return int(time.time()) if now is None else int(now)


@contextmanager
def _write():
    with store._WRITE_LOCK, closing(store._connect()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        yield conn


def _one(conn, sql, args=()):
    cur = conn.execute(sql, args)
    row = cur.fetchone()
    return dict(zip([col[0] for col in cur.description], row)) if row else None


def _rows(conn, sql, args=()):
    cur = conn.execute(sql, args)
    names = [col[0] for col in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def _user(conn, email, *, active=False):
    row = _one(conn, 'SELECT user_id,seed,status,email FROM user_auth WHERE email=?', (email,))
    if not row or (active and row['status'] != 'active'):
        raise PromotionError('account_not_active', '请先完成邮箱验证并确认账号正常。')
    return row


def _claim(conn, uid):
    return _configured(_one(conn, 'SELECT * FROM promotion_claims WHERE user_id=? ORDER BY redeemed_at,rowid LIMIT 1', (uid,)))


def _has_payment(conn, email, exclude=None):
    return bool(conn.execute('''SELECT 1 FROM orders o WHERE o.email=? AND o.order_id!=?
        AND ((EXISTS(SELECT 1 FROM payment_receipts p WHERE p.order_id=o.order_id
            AND p.amount_minor>0 AND p.provider NOT IN ('admin','mock')))
          OR (o.status IN ('paid','refunding','refunded') AND COALESCE(o.payment_provider,'')!='admin'
            AND CAST(o.amount AS REAL)>0)) LIMIT 1''', (email, exclude or '')).fetchone())


def create_campaign(name, code=None, *, starts_at, ends_at, max_claims=None, now=None,
                    rules=None, eligibility_group='newcomer', audience='never_paid',
                    public=True, source_label='', source_url=''):
    rules = _rules(rules)
    if code is None:
        code = secrets.token_hex(4)
    if (not isinstance(name, str) or not name.strip() or len(name) > 120
            or not isinstance(code, str) or not code.strip() or len(code) > 80
            or type(starts_at) is not int or type(ends_at) is not int or ends_at <= starts_at
            or (max_claims is not None and (type(max_claims) is not int or max_claims < 1))
            or not isinstance(eligibility_group, str)
            or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,79}', eligibility_group)
            or audience not in ('never_paid', 'all') or type(public) is not bool
            or not isinstance(source_label, str) or len(source_label) > 200
            or not isinstance(source_url, str) or len(source_url) > 2048):
        raise PromotionError('invalid_campaign', '活动参数无效。')
    if source_url:
        try:
            parsed = urlsplit(source_url)
            valid = (parsed.scheme in ('http', 'https') and parsed.hostname
                     and parsed.username is None and parsed.password is None and parsed.port != 0
                     and not any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch == chr(92) for ch in source_url))
        except ValueError:
            valid = False
        if not valid:
            raise PromotionError('invalid_campaign', '来源链接必须为安全的 HTTP 或 HTTPS 地址。')
    code = code.strip().upper()
    with _write() as conn:
        if conn.execute('SELECT 1 FROM promotion_campaigns WHERE code=?', (code,)).fetchone():
            raise PromotionError('duplicate_code', '活动码已存在。')
        cid = uuid.uuid4().hex
        conn.execute("""INSERT INTO promotion_campaigns
            (id,name,code,status,starts_at,ends_at,max_claims,created_at,rules_json,
             eligibility_group,audience,public,source_label,source_url)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (cid, name.strip(), code, 'draft', starts_at, ends_at, max_claims, _now(now),
             json.dumps(rules, sort_keys=True), eligibility_group, audience, int(public), source_label.strip(), source_url))
        return _configured(_one(conn, 'SELECT * FROM promotion_campaigns WHERE id=?', (cid,)))


def set_campaign_status(campaign_id, status, now=None):
    if status not in ('draft', 'active', 'paused'):
        raise PromotionError('invalid_status', '活动状态无效。')
    with _write() as conn:
        if not conn.execute('UPDATE promotion_campaigns SET status=? WHERE id=?', (status, campaign_id)).rowcount:
            raise PromotionError('campaign_missing', '活动不存在。')
        return _configured(_one(conn, 'SELECT * FROM promotion_campaigns WHERE id=?', (campaign_id,)))


def list_campaigns():
    with closing(store._connect()) as conn:
        return [_configured(row) for row in _rows(conn, '''SELECT c.*,
            (SELECT COUNT(*) FROM promotion_claims x WHERE x.campaign_id=c.id) AS claims,
            (SELECT COUNT(*) FROM promotion_claims x WHERE x.campaign_id=c.id AND x.started_at IS NOT NULL) AS activations,
            (SELECT COUNT(*) FROM promotion_signins s JOIN promotion_claims x ON x.id=s.claim_id WHERE x.campaign_id=c.id) AS signins,
            (SELECT COUNT(*) FROM promotion_purchase_bonuses b JOIN promotion_claims x ON x.id=b.claim_id WHERE x.campaign_id=c.id) AS first_purchases
            FROM promotion_campaigns c WHERE c.source='campaign' ORDER BY c.created_at DESC,c.id''')]


def _reward(conn, claim, tier, seconds, kind, now):
    rid = uuid.uuid4().hex
    conn.execute('''INSERT INTO promotion_rewards
        (id,claim_id,tier,kind,seconds,remaining_seconds,created_at,activate_before,status)
        VALUES(?,?,?,?,?,?,?,?,?)''', (rid, claim['id'], tier, kind, seconds, seconds, now, now + claim['rules']['activation_days'] * DAY, 'pending'))
    return rid


def redeem(email, code, now=None):
    ts = _now(now)
    with _write() as conn:
        user = _user(conn, email, active=True)
        campaign = _configured(_one(conn, 'SELECT * FROM promotion_campaigns WHERE code=?', (str(code).strip().upper(),)))
        if not campaign or campaign['source'] != 'campaign' or campaign['status'] != 'active' or not campaign['starts_at'] <= ts < campaign['ends_at']:
            raise PromotionError('code_unavailable', '活动码无效、尚未开放或已结束。')
        if conn.execute('SELECT 1 FROM promotion_claims WHERE user_id=? AND eligibility_group=?',
                        (user['user_id'], campaign['eligibility_group'])).fetchone():
            raise PromotionError('already_claimed', '本轮礼包已经领取。')
        if campaign['audience'] == 'never_paid' and _has_payment(conn, email):
            raise PromotionError('not_eligible', '此礼包仅限尚未成功付费的用户。')
        count = conn.execute('SELECT COUNT(*) FROM promotion_claims WHERE campaign_id=?', (campaign['id'],)).fetchone()[0]
        if campaign['max_claims'] is not None and count >= campaign['max_claims']:
            raise PromotionError('campaign_full', '本次活动领取名额已满。')
        rules = campaign['rules']
        claim = {'id': uuid.uuid4().hex, 'rules': rules}
        conn.execute("""INSERT INTO promotion_claims
            (id,user_id,campaign_id,redeemed_at,activation_deadline,rules_json,eligibility_group,audience)
            VALUES(?,?,?,?,?,?,?,?)""",
            (claim['id'], user['user_id'], campaign['id'], ts, ts + rules['activation_days'] * DAY,
             json.dumps(rules, sort_keys=True), campaign['eligibility_group'], campaign['audience']))
        reconcile_paid(conn, email, ts)
        seconds = (newcomer_upgrade(conn, user, rules['welcome_tier'], rules['welcome_hours'] * 3600, ts)
                   if campaign['eligibility_group'] == 'newcomer' else rules['welcome_hours'] * 3600)
        rid = _reward(conn, claim, rules['welcome_tier'], seconds, 'welcome', ts)
        if not seconds:
            conn.execute("UPDATE promotion_rewards SET status='superseded' WHERE id=?", (rid,))
        reconcile_paid(conn, email, ts)
        _start_merged_claims(conn, user, ts)
        result = _state(conn, user, ts, campaign_id=campaign['id'])
        result['newcomer_remaining_seconds'] = seconds
        return result


def _paid_windows(conn, email, tier):
    from utils.entitlements import _order_window
    rows = conn.execute('SELECT ' + store._ORDER_COLS + " FROM orders WHERE email=? AND status='paid'", (email,)).fetchall()
    windows = []
    for row in rows:
        window = _order_window(store._order_row_to_dict(row), conn=conn)
        if window and window[0] == tier:
            windows.append((window[1], window[2]))
    return sorted(windows)


def reconcile_paid(conn, email, now):
    """Called in payment/admin settlement transactions, not reliant on page polling."""
    user = _one(conn, 'SELECT user_id FROM user_auth WHERE email=?', (email,))
    if not user:
        return
    for tier in ('plus', 'pro'):
        windows = _paid_windows(conn, email, tier)
        for reward in _rows(conn, """SELECT r.*,c.rules_json FROM promotion_rewards r JOIN promotion_claims c ON c.id=r.claim_id
                WHERE c.user_id=? AND r.tier=? AND (r.status IN ('active','pending','paused')
                OR (r.status='superseded' AND r.kind='welcome' AND r.seconds=0))""", (user['user_id'], tier)):
            grace = _rules(json.loads(reward['rules_json']))['activation_days'] * DAY
            if reward['status'] == 'active':
                overlap = next(((start, end) for start, end in windows
                                if start < reward['expires_at'] and end > reward['activated_at']), None)
                if overlap:
                    stop = max(overlap[0], reward['started_at'])
                    remaining = max(0, min(reward['remaining_seconds'], reward['expires_at'] - stop))
                    end = max(end for start, end in windows if end > overlap[0])
                    conn.execute("UPDATE promotion_rewards SET status='paused',remaining_seconds=?,expires_at=NULL,activate_before=MAX(activate_before,?) WHERE id=?",
                                 (remaining, end + grace, reward['id']))
            else:
                # Queue only rewards still eligible when the paid interval began.
                for start, end in windows:
                    if start <= reward['activate_before'] and end > max(reward['created_at'], now):
                        conn.execute('UPDATE promotion_rewards SET activate_before=MAX(activate_before,?) WHERE id=?', (end + grace, reward['id']))
            if reward['kind'] == 'welcome':
                conn.execute('UPDATE promotion_claims SET activation_deadline=(SELECT activate_before FROM promotion_rewards WHERE id=?) WHERE id=?', (reward['id'], reward['claim_id']))


def _date(now):
    return datetime.fromtimestamp(now, timezone(timedelta(hours=8))).date().isoformat()


def _state(conn, user, now, campaign_id=None, code=None):
    claims = [_configured(row) for row in _rows(conn,
        'SELECT * FROM promotion_claims WHERE user_id=? ORDER BY redeemed_at,rowid', (user['user_id'],))]
    owned = {claim['campaign_id']: claim for claim in claims}
    groups = {claim['eligibility_group'] for claim in claims}
    paid = _has_payment(conn, user['email'])
    blocked = {tier: any(start <= now < end for start, end in _paid_windows(conn, user['email'], tier))
               for tier in EIDS.values()}
    rewards = _rows(conn, """SELECT r.*,c.campaign_id,p.name AS campaign_name,p.source
        FROM promotion_rewards r JOIN promotion_claims c ON c.id=r.claim_id
        JOIN promotion_campaigns p ON p.id=c.campaign_id
        WHERE c.user_id=? ORDER BY r.created_at,r.rowid""", (user['user_id'],))
    for reward in rewards:
        deadline = reward['expires_at'] if reward['status'] == 'active' else reward['activate_before']
        if reward['status'] in ('active', 'pending', 'paused') and deadline is not None and now >= deadline:
            reward['status'] = 'expired'
        reward['blocked_by_paid'] = blocked[reward['tier']]
    requested_code = str(code).strip().upper() if code is not None else None
    campaigns = []
    for row in _rows(conn, """SELECT p.*,
            (SELECT COUNT(*) FROM promotion_claims c WHERE c.campaign_id=p.id) AS claim_count
            FROM promotion_campaigns p WHERE p.source='campaign' ORDER BY p.created_at,p.rowid"""):
        campaign = _configured(row)
        claim = owned.get(campaign['id'])
        if not (claim or (campaign['public'] and campaign['status'] != 'draft') or campaign['code'] == requested_code):
            continue
        rules = claim['rules'] if claim else campaign['rules']
        signins = (_rows(conn, 'SELECT date,created_at FROM promotion_signins WHERE claim_id=? ORDER BY date',
                         (claim['id'],)) if claim else [])
        can_checkin = bool(claim and rules['checkin_enabled'] and user['status'] == 'active'
            and claim['started_at'] is not None and now < claim['checkin_deadline']
            and len(signins) < rules['checkin_limit'] and not any(s['date'] == _date(now) for s in signins))
        eligible = bool(user['status'] == 'active' and campaign['status'] == 'active'
            and campaign['starts_at'] <= now < campaign['ends_at']
            and campaign['eligibility_group'] not in groups
            and (campaign['audience'] == 'all' or not paid)
            and (campaign['max_claims'] is None or campaign['claim_count'] < campaign['max_claims']))
        campaign.update(claim=claim, participating=bool(claim), eligible=eligible,
                        rules=rules, signins=signins, can_checkin=can_checkin)
        campaigns.append(campaign)
    selected = None
    if requested_code is not None:
        selected = next((c for c in campaigns if c['code'] == requested_code), None)
    elif campaign_id is not None:
        selected = next((c for c in campaigns if c['id'] == campaign_id), None)
    elif campaigns:
        def priority(campaign):
            own_rewards = [r for r in rewards if r['campaign_id'] == campaign['id']]
            if campaign['can_checkin'] or any(r['status'] in ('pending', 'paused') and not r['blocked_by_paid'] for r in own_rewards):
                return 0
            if any(r['status'] == 'active' for r in own_rewards):
                return 1
            if campaign['eligible']:
                return 2
            if campaign['participating']:
                return 3
            return 4
        selected = min(campaigns, key=priority)
    claim = selected['claim'] if selected else None
    rules = selected['rules'] if selected else None
    result = dict(participating=bool(claim), campaign=selected, claim=claim,
                  campaigns=campaigns, claims=claims, eligible=bool(selected and selected['eligible']), rules=rules,
                  rewards=rewards, signins=selected['signins'] if selected else [], entries=[],
                  can_checkin=bool(selected and selected['can_checkin']),
                  first_purchase={'eligible': False, 'expires_at': None})
    if claim:
        until = claim['redeemed_at'] + rules['first_purchase_days'] * DAY
        result['first_purchase'] = {'eligible': bool(rules['first_purchase_enabled'] and now < until and not paid),
                                    'expires_at': until}
    for eid, tier in EIDS.items():
        mount = live(conn, user['user_id'], eid, now)
        if mount:
            result['entries'].append(dict(tier=tier, eid=eid, entitlement_id=eid, entry_url='/chat/enter/' + eid,
                                          expires_at=mount.expires_at))
    return result


def state(email, now=None, campaign_id=None, code=None):
    ts = _now(now)
    with _write() as conn:
        user = _user(conn, email)
        reconcile_paid(conn, email, ts)
        _start_merged_claims(conn, user, ts)
        return _state(conn, user, ts, campaign_id=campaign_id, code=code)


def live(conn, uid, eid, now, new_entry=False):
    tier = EIDS.get(eid)
    if not tier:
        return None
    user = _one(conn, 'SELECT email,seed,status FROM user_auth WHERE user_id=?', (uid,))
    if not user or user['status'] != 'active' or any(start <= now < end for start, end in _paid_windows(conn, user['email'], tier)):
        return None
    row = _one(conn, '''SELECT r.account_id,r.generation,MAX(r.expires_at) AS expires_at
        FROM promotion_rewards r JOIN promotion_claims c ON c.id=r.claim_id
        WHERE c.user_id=? AND r.tier=? AND r.status='active' AND r.expires_at>?
          AND r.generation=(SELECT MAX(previous.generation) FROM promotion_rewards previous
              JOIN promotion_claims owner ON owner.id=previous.claim_id
              WHERE owner.user_id=c.user_id AND previous.tier=r.tier AND previous.started_at IS NOT NULL)
        GROUP BY r.account_id,r.generation ORDER BY expires_at DESC LIMIT 1''', (uid, tier, now))
    if not row:
        return None
    from utils import promotion_pool
    account = conn.execute('SELECT token,plan_type,status FROM accounts WHERE account_id=?', (row['account_id'],)).fetchone()
    if not account or tuple(account[1:]) != (tier, 'healthy') or promotion_pool.purpose(conn, row['account_id']) != 'benefits':
        return None
    if new_entry:
        from utils.seed_lifecycle import _candidate_denial
        if _candidate_denial(conn, account[0], tier, user['seed'], 0, 'shared', now, trial=True):
            return None
    return Mount(**row)


def activate(email, reward_id, now=None):
    from utils import promotion_pool
    import utils.antiban  # Resolve health imports before acquiring the store lock.
    ts = _now(now)
    with _write() as conn:
        user = _user(conn, email, active=True)
        reconcile_paid(conn, email, ts)
        reward = _one(conn, '''SELECT r.* FROM promotion_rewards r
            JOIN promotion_claims c ON c.id=r.claim_id WHERE r.id=? AND c.user_id=?''',
            (reward_id, user['user_id']))
        if not reward:
            raise PromotionError('reward_missing', '奖励不存在。')
        claim = _configured(_one(conn, 'SELECT * FROM promotion_claims WHERE id=?', (reward['claim_id'],)))
        if reward['status'] not in ('active', 'pending', 'paused'):
            raise PromotionError('reward_expired', '奖励已结束或已合并至更大的新人礼包。')
        if reward['status'] == 'active':
            if reward['expires_at'] <= ts:
                raise PromotionError('reward_expired', '奖励时长已用完。')
            _start_merged_claims(conn, user, ts)
            return _state(conn, user, ts, campaign_id=claim['campaign_id'])
        if ts >= reward['activate_before']:
            raise PromotionError('reward_expired', '奖励开启期限已过。')
        if any(start <= ts < end for start, end in _paid_windows(conn, email, reward['tier'])):
            return _state(conn, user, ts, campaign_id=claim['campaign_id'])
        existing = live(conn, user['user_id'], 'promotion-' + reward['tier'], ts)
        account_id = existing.account_id if existing else promotion_pool.choose(conn, reward['tier'], user['seed'], ts)
        if not account_id:
            raise PromotionError('supply_unavailable', '福利账号暂时不可用，奖励时长尚未开始。')
        start = existing.expires_at if existing else ts
        end = start + reward['remaining_seconds']
        generation = existing.generation if existing else conn.execute('''SELECT COALESCE(MAX(r.generation),0)+1 FROM promotion_rewards r JOIN promotion_claims c ON c.id=r.claim_id WHERE c.user_id=? AND r.tier=? AND r.started_at IS NOT NULL''', (user['user_id'], reward['tier'])).fetchone()[0]
        conn.execute("UPDATE promotion_rewards SET started_at=?,expires_at=?,status='active',account_id=?,generation=?,activated_at=? WHERE id=?", (start, end, account_id, generation, ts, reward_id))
        # Prior rows retain their individual durations; one mount carries the full queue.
        if claim['started_at'] is None and reward['kind'] == 'welcome':
            conn.execute('UPDATE promotion_claims SET started_at=?,checkin_deadline=? WHERE id=?', (ts, ts + claim['rules']['checkin_days'] * DAY, claim['id']))
        _start_merged_claims(conn, user, ts)
        return _state(conn, user, ts, campaign_id=claim['campaign_id'])


def checkin(email, now=None, campaign_id=None):
    ts = _now(now)
    with _write() as conn:
        user = _user(conn, email, active=True)
        reconcile_paid(conn, email, ts)
        current = _state(conn, user, ts, campaign_id=campaign_id)
        if not current['can_checkin']:
            raise PromotionError('checkin_unavailable', '今日已签到、尚未开启体验或本轮签到已结束。')
        claim = current['claim']
        rules = claim['rules']
        seconds = rules['checkin_hours'] * 3600
        conn.execute('INSERT INTO promotion_signins VALUES(?,?,?)', (claim['id'], _date(ts), ts))
        count = len(current['signins']) + 1
        awards = [('plus', seconds, 'checkin')]
        if str(count) in rules['milestones']:
            awards.append(('pro', rules['milestones'][str(count)] * 3600, 'milestone'))
        for tier, seconds, kind in awards:
            rid = _reward(conn, claim, tier, seconds, kind, ts)
            mount = live(conn, user['user_id'], 'promotion-' + tier, ts)
            if mount:
                # Append each interval to the live queue, preserving its identity.
                # Paid, expired and obsolete generations cannot supply a mount.
                conn.execute("UPDATE promotion_rewards SET started_at=?,expires_at=?,account_id=?,generation=?,activated_at=?,status='active' WHERE id=?",
                             (mount.expires_at, mount.expires_at + seconds, mount.account_id, mount.generation, ts, rid))
        reconcile_paid(conn, email, ts)
        return _state(conn, user, ts, campaign_id=claim['campaign_id'])


def first_purchase_bonus(conn, order, paid_at, now):
    if paid_at is None or order['payment_provider'] in ('admin', 'mock') or not order['amount_minor']:
        return
    user = _one(conn, 'SELECT user_id FROM user_auth WHERE email=?', (order['email'],))
    days = order['duration_seconds'] // DAY
    if (not user or order['snapshot_density'] != 'shared' or days not in (30, 90)
            or _has_payment(conn, order['email'], order['order_id'])):
        return
    for row in _rows(conn, 'SELECT * FROM promotion_claims WHERE user_id=? ORDER BY redeemed_at,rowid', (user['user_id'],)):
        claim = _configured(row)
        rules = claim['rules']
        if (rules['first_purchase_enabled'] and claim['redeemed_at'] <= paid_at
                < claim['redeemed_at'] + rules['first_purchase_days'] * DAY):
            conn.execute('INSERT OR IGNORE INTO promotion_purchase_bonuses VALUES(?,?,?,?)',
                         (order['order_id'], claim['id'], (3 if days == 30 else 9) * DAY, now))
            return


def campaign_records(campaign_id):
    """Admin-only audit projection. No upstream credentials or chat content."""
    with closing(store._connect()) as conn:
        return _rows(conn, '''SELECT c.id,a.email,c.redeemed_at,c.started_at,c.activation_deadline,
            (SELECT COUNT(*) FROM promotion_signins s WHERE s.claim_id=c.id) AS signin_count,
            (SELECT MIN(b.created_at) FROM promotion_purchase_bonuses b WHERE b.claim_id=c.id) AS first_purchase
            FROM promotion_claims c JOIN user_auth a ON a.user_id=c.user_id
            WHERE c.campaign_id=? ORDER BY c.redeemed_at DESC,c.id''', (campaign_id,))


def save_pending_code(email, code):
    code = str(code).strip().upper()
    if not code or len(code) > 80:
        raise PromotionError('invalid_code', '活动码格式无效。')
    with _write() as conn:
        user = _user(conn, email)
        conn.execute('INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                     ('promotion.pending:' + user['user_id'], code))


def consume_pending_code(email, now=None):
    with closing(store._connect()) as conn:
        user = _user(conn, email, active=True)
        key = 'promotion.pending:' + user['user_id']
        row = conn.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    if not row:
        return None
    try:
        result = redeem(email, row[0], now=now)
    except PromotionError as exc:
        if exc.code != 'already_claimed':
            raise
        result = state(email, now=now)
    with _write() as conn:
        conn.execute('DELETE FROM meta WHERE key=? AND value=?', (key, row[0]))
    return result


def newcomer_upgrade(conn, user, tier, total, now):
    """Replace only newcomer experience, preserving elapsed time and other gifts."""
    previous = _one(conn, 'SELECT * FROM newcomer_experience WHERE user_id=? AND tier=?', (user['user_id'], tier))
    rows = _rows(conn, """SELECT r.* FROM promotion_rewards r JOIN promotion_claims c ON c.id=r.claim_id
        WHERE c.user_id=? AND r.tier=? AND (r.kind='referral_invitee' OR (r.kind='welcome' AND c.eligibility_group='newcomer'))
        AND r.status!='superseded'""", (user['user_id'], tier))
    prior_total = previous['total_seconds'] if previous else max([r['seconds'] for r in rows] + [0])
    if total <= prior_total:
        return 0
    used = previous['used_seconds'] if previous else 0
    for row in rows:
        if row['started_at'] is not None:
            used += max(0, row['seconds'] - row['remaining_seconds'])
            if row['status'] == 'active':
                used += max(0, min(row['remaining_seconds'], now - row['started_at']))
    if tier == 'plus' and not previous:
        window = conn.execute('SELECT started_at,expires_at FROM trial_windows WHERE email=?', (user['email'],)).fetchone()
        if window and window[0] is not None:
            used += max(0, min(3600, now - window[0]))
    for row in rows:
        conn.execute("UPDATE promotion_rewards SET status='superseded',remaining_seconds=0 WHERE id=?", (row['id'],))
    # Remove holes left by superseded welcome intervals. Other earned gifts
    # retain every unconsumed second; future queued intervals start at now.
    cursor = now
    surviving = _rows(conn, """SELECT r.* FROM promotion_rewards r
        JOIN promotion_claims c ON c.id=r.claim_id WHERE c.user_id=? AND r.tier=?
        AND r.status='active' AND r.expires_at>? ORDER BY r.started_at,r.rowid""",
        (user['user_id'], tier, now))
    for reward in surviving:
        remaining = max(0, reward['expires_at'] - max(now, reward['started_at']))
        conn.execute('UPDATE promotion_rewards SET started_at=?,expires_at=?,remaining_seconds=? WHERE id=?',
                     (cursor, cursor + remaining, remaining, reward['id']))
        cursor += remaining
    if tier == 'plus':
        conn.execute('UPDATE trial_windows SET started_at=COALESCE(started_at,?),expires_at=MIN(COALESCE(expires_at,?),?) WHERE email=?', (now,now,now,user['email']))
    conn.execute('INSERT INTO newcomer_experience VALUES(?,?,?,?) ON CONFLICT(user_id,tier) DO UPDATE SET total_seconds=excluded.total_seconds,used_seconds=excluded.used_seconds',
                 (user['user_id'],tier,total,used))
    return max(0,total-used)


def _start_merged_claims(conn, user, now):
    """A smaller welcome joins real newcomer activation, never unrelated gifts.

    Zero-second rows remain an audit trail, not activatable time. Historical
    activation also proves participation, so a later, smaller campaign can
    begin today even after that original experience has ended. Paid periods
    preserve the claim deadline and defer the new campaign's check-in clock.
    """
    if user['status'] != 'active':
        return
    claims = _rows(conn, """SELECT c.*,r.id AS reward_id,r.tier FROM promotion_claims c
        JOIN promotion_rewards r ON r.claim_id=c.id
        WHERE c.user_id=? AND c.eligibility_group='newcomer'
          AND r.kind='welcome' AND r.seconds=0""", (user['user_id'],))
    for row in claims:
        conn.execute("UPDATE promotion_rewards SET status='superseded' WHERE id=?", (row['reward_id'],))
        if row['started_at'] is not None or now >= row['activation_deadline']:
            continue
        if any(start <= now < end for start, end in _paid_windows(conn, user['email'], row['tier'])):
            continue
        proof = conn.execute("""SELECT 1 FROM promotion_rewards r
            JOIN promotion_claims c ON c.id=r.claim_id
            WHERE c.user_id=? AND r.tier=? AND r.seconds>0 AND r.activated_at<=?
              AND (r.kind='referral_invitee' OR (r.kind='welcome' AND c.eligibility_group='newcomer'))
            LIMIT 1""", (user['user_id'], row['tier'], now)).fetchone()
        if proof:
            rules = _rules(json.loads(row['rules_json']))
            conn.execute('UPDATE promotion_claims SET started_at=?,checkin_deadline=? WHERE id=? AND started_at IS NULL',
                         (now, now + rules['checkin_days'] * DAY, row['id']))
