"""A1 验收单测：public_seats 迁移 + tier 限制解除。"""
import pytest
from mirror_control import clock, public_pool_policy
from mirror_control.public_pool_policy import _validate_public_on

from tests.conftest import add_account

AT = 1767225600


def _insert_pool_lease(c, account_id, lease_id, at):
    """直接写一条活跃公益租约（不经分配器）。"""
    c.execute(
        "INSERT INTO pool_leases(site,lease_id,request_id,account_id,seat,created_at,expires_at)"
        " VALUES ('public',?,?,?,'s1',?,?)",
        (lease_id, f'req-{lease_id}', account_id, at, at + 1800),
    )


def _insert_pb_lease(c, account_id, at):
    """插一条 pb_leases 商业历史记录（满足外键约束）。"""
    c.execute("INSERT OR IGNORE INTO pb_visitors VALUES ('vh-test', ?)", (at,))
    c.execute(
        "INSERT OR IGNORE INTO pb_owners(visitor_hash, account_id) VALUES ('vh-test', ?)",
        (account_id,),
    )
    owner_id = c.execute("SELECT id FROM pb_owners WHERE account_id=?", (account_id,)).fetchone()[0]
    c.execute(
        "INSERT INTO pb_leases"
        "(lease_id,owner_id,visitor_hash,account_id,tier,created_at,activity_at,expires_at)"
        " VALUES ('pb-hist-1',?,'vh-test',?,'plus',?,?,?)",
        (owner_id, account_id, at, at, at + 3600),
    )


# ── 1. free tier 号调用 set_site('public') 成功 ──────────────────────────────

def test_free_tier_set_site_public_succeeds(db):
    with clock.frozen(AT):
        add_account(db, 'free-acc', tier='free')
        db.write_now(lambda c: public_pool_policy.set_site_on(c, 'free-acc', 'public', AT))
        site = db.read_now(lambda c: c.execute(
            "SELECT site FROM account_serving_sites WHERE account_id='free-acc'"
        ).fetchone()['site'])
    assert site == 'public'


# ── 2. public_seats=6：6 个占用允许，第 7 个报 over_capacity ─────────────────

def test_custom_seat_cap_6_allows_6_blocks_7(db):
    with clock.frozen(AT):
        add_account(db, 'cap6-acc')

        def setup(c):
            c.execute(
                "INSERT INTO account_serving_sites(account_id,site,configured_at,public_seats)"
                " VALUES ('cap6-acc','public',?,6)",
                (AT,),
            )
            for i in range(6):
                _insert_pool_lease(c, 'cap6-acc', f'lease-cap6-{i}', AT)

        db.write_now(setup)

        # 6 个占用时不报错
        db.write_now(lambda c: _validate_public_on(c, 'cap6-acc', AT))

        # 插第 7 个
        db.write_now(lambda c: _insert_pool_lease(c, 'cap6-acc', 'lease-cap6-6', AT))
        with pytest.raises(ValueError, match='public_account_over_capacity'):
            db.write_now(lambda c: _validate_public_on(c, 'cap6-acc', AT))


# ── 3. 默认 public_seats=3：第 4 个占用报 over_capacity ──────────────────────

def test_default_seat_cap_3_blocks_4th(db):
    with clock.frozen(AT):
        add_account(db, 'default-acc')

        def setup(c):
            # 不设 public_seats，使用 DEFAULT 3
            c.execute(
                "INSERT INTO account_serving_sites(account_id,site,configured_at)"
                " VALUES ('default-acc','public',?)",
                (AT,),
            )
            for i in range(3):
                _insert_pool_lease(c, 'default-acc', f'lease-def-{i}', AT)

        db.write_now(setup)

        # 3 个时不报错
        db.write_now(lambda c: _validate_public_on(c, 'default-acc', AT))

        # 插第 4 个
        db.write_now(lambda c: _insert_pool_lease(c, 'default-acc', 'lease-def-3', AT))
        with pytest.raises(ValueError, match='public_account_over_capacity'):
            db.write_now(lambda c: _validate_public_on(c, 'default-acc', AT))


# ── 4. plus/pro 号照样能 set_site public（回归） ──────────────────────────────

def test_plus_and_pro_can_set_site_public(db):
    with clock.frozen(AT):
        add_account(db, 'plus-acc', tier='plus')
        add_account(db, 'pro-acc', tier='pro')
        db.write_now(lambda c: public_pool_policy.set_site_on(c, 'plus-acc', 'public', AT))
        db.write_now(lambda c: public_pool_policy.set_site_on(c, 'pro-acc', 'public', AT))

    rows = db.read_now(lambda c: dict(c.execute(
        "SELECT account_id, site FROM account_serving_sites"
        " WHERE account_id IN ('plus-acc','pro-acc')"
    )))
    assert rows == {'plus-acc': 'public', 'pro-acc': 'public'}


# ── 5. 有商业历史的号转 public 被拦截（回归） ─────────────────────────────────

def test_commercial_history_blocks_public(db):
    with clock.frozen(AT):
        add_account(db, 'hist-acc')

        def setup(c):
            _insert_pb_lease(c, 'hist-acc', AT)

        db.write_now(setup)

        with pytest.raises(ValueError, match='public_account_has_commercial_history'):
            db.write_now(lambda c: public_pool_policy.set_site_on(c, 'hist-acc', 'public', AT))
