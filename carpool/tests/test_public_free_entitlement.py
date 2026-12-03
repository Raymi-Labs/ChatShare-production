"""C1: pb_free_entitlements 自动发放与公益时间额度新参数。"""
from carpool import clock
from carpool import public_benefit as pb
from carpool import public_quota as quota
from carpool.public_benefit import ensure_free_entitlement_on
from tests.conftest import add_public_account as add_account

AT = 1767225600  # 2026-01-01 00:00:00 UTC


def test_ensure_creates_row_on_first_call(db):
    def run(c):
        ensure_free_entitlement_on(c, 'user-abc', AT)
        rows = c.execute(
            'SELECT * FROM pb_free_entitlements WHERE subject=?', ('user-abc',)
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]['tier'] == 'plus'
        assert rows[0]['pool_policy'] == 'public_shared'
        assert rows[0]['created_at'] == AT
    db.write_now(run)


def test_ensure_is_idempotent(db):
    def run(c):
        ensure_free_entitlement_on(c, 'user-abc', AT)
        ensure_free_entitlement_on(c, 'user-abc', AT + 1000)
        rows = c.execute(
            'SELECT * FROM pb_free_entitlements WHERE subject=?', ('user-abc',)
        ).fetchall()
        assert len(rows) == 1
    db.write_now(run)


def _insert_used(c, visitor, seconds, at, tier='plus'):
    """插入一条已结束的 quota lease，时长 seconds，结束于 at。"""
    c.execute(
        'INSERT OR IGNORE INTO pb_owners(visitor_hash,account_id) VALUES (?,?)',
        (visitor, 'acc-1'))
    owner = c.execute('SELECT id FROM pb_owners WHERE visitor_hash=? AND account_id=?',
                      (visitor, 'acc-1')).fetchone()[0]
    lease_id = f'lease-used-{seconds}'
    start = at - seconds
    c.execute(
        'INSERT INTO pb_leases(lease_id,owner_id,visitor_hash,account_id,tier,'
        'created_at,activity_at,released_at,release_reason) VALUES (?,?,?,?,?,?,?,?,?)',
        (lease_id, owner, visitor, 'acc-1', tier, start, at, at, 'quota_expired'))
    c.execute(
        'INSERT INTO pb_quota_leases'
        '(lease_id,visitor_hash,reserved_until,started_at,deadline) VALUES (?,?,?,?,?)',
        (lease_id, visitor, start, start, at))


# epoch 足够早，registered_at 在 epoch 之后且距 at 仅 200 秒，
# first_entered_at = at-100，使 _new_until 返回 at-100+WEEK（远大于 at）。
_EPOCH_NEW = AT - 700000
_REG_NEW = AT - 200
_ENTER_NEW = AT - 100


def _visitor_new(c, at):
    """建一个新用户 visitor，_new_until 返回非零。"""
    token = pb.create_visitor_on(c, at)
    visitor = pb._digest(token)
    c.execute(
        'INSERT INTO pb_quota_profiles(visitor_hash,registered_at,first_entered_at) VALUES (?,?,?)',
        (visitor, _REG_NEW, _ENTER_NEW))
    return token, visitor


def _visitor_old(c, at):
    """建一个无 profile 的老用户 visitor，_new_until 返回 0。"""
    token = pb.create_visitor_on(c, at)
    visitor = pb._digest(token)
    return token, visitor


def test_old_user_5h_61min_denied(db):
    with clock.frozen(AT):
        add_account(db, 'acc-1', tier='plus')
    def run(c):
        _, visitor = _visitor_old(c, AT)
        _insert_used(c, visitor, 61 * 60, AT)
        snap = quota.snapshot(c, visitor, AT, AT - 1)
        assert snap['plus']['seconds'] < quota.MINIMUM
    db.write_now(run)


def test_old_user_5h_55min_allowed(db):
    with clock.frozen(AT):
        add_account(db, 'acc-1', tier='plus')
    def run(c):
        _, visitor = _visitor_old(c, AT)
        _insert_used(c, visitor, 55 * 60, AT)
        snap = quota.snapshot(c, visitor, AT, AT - 1)
        assert snap['plus']['seconds'] >= quota.MINIMUM
    db.write_now(run)


def test_new_user_5h_91min_denied(db):
    with clock.frozen(AT):
        add_account(db, 'acc-1', tier='plus')
    def run(c):
        _, visitor = _visitor_new(c, AT)
        _insert_used(c, visitor, 91 * 60, AT)
        snap = quota.snapshot(c, visitor, AT, _EPOCH_NEW)
        assert snap['plus']['seconds'] < quota.MINIMUM
    db.write_now(run)


def test_new_user_5h_85min_allowed(db):
    with clock.frozen(AT):
        add_account(db, 'acc-1', tier='plus')
    def run(c):
        _, visitor = _visitor_new(c, AT)
        _insert_used(c, visitor, 85 * 60, AT)
        snap = quota.snapshot(c, visitor, AT, _EPOCH_NEW)
        assert snap['plus']['seconds'] >= quota.MINIMUM
    db.write_now(run)
