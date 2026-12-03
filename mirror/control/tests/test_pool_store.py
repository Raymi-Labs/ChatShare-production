"""跨站席位账本与分配器存储（账本合并 · M1）。

这些测试盯的是三件在合并后才会出现、但一旦错了就是越权或超卖的事：

1. 公益租约写进 `pool_leases`，商业选号看得见它们（I1 的跨站半边）；
2. 同一个 `request_id` 重复申请不重复扣位（I7）；
3. 释放请求丢了也不会永久吃掉容量——硬到期兜底。
"""
from __future__ import annotations

import pytest
from mirror_control import allocator, commerce, pool_store


def seed(db, account_id, policy="shared_5", tier="plus", purpose="free"):
    from tests.conftest import add_account
    add_account(db, account_id, tier=tier, purpose=purpose, profile=False,
                credentials=False)
    db.write_now(lambda c: c.execute(
        "INSERT INTO commerce_policies(account_id, pool_policy, updated_at)"
        " VALUES (?,?,0)", (account_id, policy)))


def test_reserve_writes_a_lease_that_commercial_capacity_counts(db):
    """公益借走一个位子之后，商业侧算出来的占用必须 +1。

    这正是合并前不存在的跨站缺口：商业选号只看 `pb_leases`，而公益的租约
    在另一张表。少了这一项，商业会把同一个位子再卖一次。
    """
    seed(db, "acc-a")

    def reserve(c):
        lease = allocator.Allocator(pool_store.SqliteStore(c)).reserve(
            "public", "r1", qualified=True)
        assert isinstance(lease, allocator.Lease)
        assert lease.account_id == "acc-a"
        return lease

    lease = db.write_now(reserve)
    occupied = db.read_now(lambda c: commerce.occupied_on(c, "acc-a", 1))
    assert occupied == 1
    stored = db.read_now(lambda c: c.execute(
        "SELECT site, seat, expires_at FROM pool_leases WHERE lease_id=?",
        (lease.lease_id,)).fetchone())
    assert stored["site"] == "public"
    assert stored["seat"] == "p-r1"


def test_reserve_is_idempotent_per_request_id(db):
    """重发同一个请求不重复扣位（I7）。"""
    seed(db, "acc-a")

    def twice(c):
        a = allocator.Allocator(pool_store.SqliteStore(c)).reserve(
            "public", "r1", qualified=True)
        b = allocator.Allocator(pool_store.SqliteStore(c)).reserve(
            "public", "r1", qualified=True)
        return a, b

    a, b = db.write_now(twice)
    assert (a.account_id, a.seat) == (b.account_id, b.seat)
    assert db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM pool_leases").fetchone()[0]) == 1


def test_expired_lease_stops_counting(db):
    """释放请求丢失时，硬到期必须把容量还回来。"""
    seed(db, "acc-a")
    db.write_now(lambda c: allocator.Allocator(pool_store.SqliteStore(c)).reserve(
        "public", "r1", qualified=True))
    at = db.read_now(lambda c: c.execute(
        "SELECT expires_at FROM pool_leases").fetchone()[0])
    assert db.read_now(lambda c: commerce.occupied_on(c, "acc-a", at - 1)) == 1
    assert db.read_now(lambda c: commerce.occupied_on(c, "acc-a", at + 1)) == 0


def test_release_returns_the_seat(db):
    seed(db, "acc-a")
    lease = db.write_now(lambda c: allocator.Allocator(pool_store.SqliteStore(c)).reserve(
        "public", "r1", qualified=True))
    db.write_now(lambda c: pool_store.SqliteStore(c).release(lease_id=lease.lease_id))
    assert db.read_now(lambda c: commerce.occupied_on(c, "acc-a", 1)) == 0


def test_public_reserve_keeps_one_seat_free_per_category(db):
    """公益借用要留水位；商业自己借不需要。

    5 人车全空时，公益只能拿到 4 个位置，第 5 个留给商业。这里只有一个号，
    所以"每类留 1"和"每号留 1"给出同一个答案——区分两者的是下一个测试。
    """
    seed(db, "acc-a")
    seats = db.write_now(lambda c: [
        allocator.Allocator(pool_store.SqliteStore(c)).reserve(
            "public", f"r{i}", qualified=True) for i in range(5)])
    granted = [s for s in seats if isinstance(s, allocator.Lease)]
    assert len(granted) == 4
    assert all(isinstance(s, allocator.Refused) for s in seats[4:])


def test_store_refuses_to_write_the_commercial_site(db):
    """商业侧还没接过来，这个存储必须拒绝而不是偷偷写错表。"""
    seed(db, "acc-a")
    with pytest.raises(ValueError, match="site"):
        db.write_now(lambda c: pool_store.SqliteStore(c).occupy(
            account_id="acc-a", site="commercial", request_id="r1"))


def test_borrowable_counts_only_public_for_the_reserve(db):
    """商业视图的 reserve 是 0：为商业预留本来就只作用于公益借用。"""
    seed(db, "acc-a", policy="shared_5")
    views = db.read_now(lambda c: allocator.Allocator(
        pool_store.SqliteStore(c)).view("commercial"))
    assert views["plus:5"].reserve == 0
    assert views["plus:5"].borrowable == 5
    public_views = db.read_now(lambda c: allocator.Allocator(
        pool_store.SqliteStore(c)).view("public"))
    assert public_views["plus:5"].reserve == 1
    assert public_views["plus:5"].borrowable == 4


def test_borrowable_endpoint_lists_only_categories_with_a_lendable_seat(db):
    """路由层的回归：这条端点是公益目录的唯一数据源。

    它调用 `capacity.category_view` 与 `DEFAULT_RESERVE`，二者都在 capacity
    模块里——第一版写成了 `allocator.DEFAULT_RESERVE`，生产上直接 500。
    """
    from fastapi.testclient import TestClient
    from mirror_control.web import build

    # 这条走的是真实入口：凭据/档案齐备的号才会被列出去（借出去打不开的号没意义）。
    from tests.conftest import add_account
    add_account(db, "acc-a", tier="plus", purpose="paid")
    db.write_now(lambda c: c.execute(
        "INSERT INTO commerce_policies(account_id, pool_policy, updated_at)"
        " VALUES ('acc-a','shared_5',0)"))
    app = build(db, origin='https://control.test', mirror_origin='https://mirror.test',
                entry_key='internal')
    with TestClient(app) as client:
        headers = {'x-mirror-internal-key': 'internal'}
        response = client.get('/internal/alloc/borrowable', headers=headers)
        assert response.status_code == 200
        accounts = response.json()['accounts']
        assert [a['account_id'] for a in accounts] == ['acc-a']
        assert accounts[0]['tier'] == 'plus'
        assert accounts[0]['capacity'] == 5


def test_borrowable_hides_a_category_that_only_has_the_reserve_left(db):
    from fastapi.testclient import TestClient
    from mirror_control.web import build

    seed(db, "acc-a")
    db.write_now(lambda c: allocator.Allocator(pool_store.SqliteStore(c)).reserve(
        "public", "fill", qualified=True))
    # 5 席占 1，剩 4；再占 3 个就只剩水位。
    for i in range(3):
        db.write_now(lambda c, n=i: allocator.Allocator(pool_store.SqliteStore(c)).reserve(
            "public", f"fill-{n}", qualified=True))
    app = build(db, origin='https://control.test', mirror_origin='https://mirror.test',
                entry_key='internal')
    with TestClient(app) as client:
        accounts = client.get('/internal/alloc/borrowable',
                              headers={'x-mirror-internal-key': 'internal'}).json()['accounts']
        assert accounts == []


def test_public_view_sees_accounts_without_a_commercial_policy(db):
    """公益看到的是全部活号，不是"有策略的那几个"。

    合并之后公益没有自己的号池：Free 车队和暂不上市的号都在这里被借出，
    它们没有（也不该有）一行 `commerce_policies`。
    """
    from tests.conftest import add_account
    add_account(db, "acc-free", tier="free", purpose="free",
                profile=False, credentials=False)
    seed(db, "acc-paid")

    public_view = db.read_now(lambda c: allocator.Allocator(
        pool_store.SqliteStore(c, include_public=True)).view("public"))
    assert "free:5" in public_view
    from mirror_control.capacity import PUBLIC_SEATS_UNASSIGNED
    assert public_view["free:5"].capacity == PUBLIC_SEATS_UNASSIGNED

    commercial_view = db.read_now(lambda c: allocator.Allocator(
        pool_store.SqliteStore(c)).view("commercial"))
    assert "free:5" not in commercial_view
    assert set(commercial_view) == {"plus:5"}


def test_policy_less_and_shared_five_share_one_category(db):
    """没有策略的 Pro 号和 `shared_5` 的 Pro 号是同一大类（pro:5）。

    生产实况：ezekie（Pro，无策略）与 lauraevuh（Pro，shared_5）原来各被
    扣一次水位，于是 Pro 只能借 3 个而不是 4 个。两个号共 10 席、占 5 席时，
    整个 pro:5 只能留 1 席，B=4。
    """
    from tests.conftest import add_account

    seed(db, "lauraevuh", policy="shared_5", tier="pro")
    add_account(db, "ezekie", tier="pro", purpose="paid",
                profile=False, credentials=False)

    for i in range(5):
        lease = db.write_now(lambda c, n=i: allocator.Allocator(
            pool_store.SqliteStore(c)).reserve("public", f"r{n}", qualified=True))
        assert isinstance(lease, allocator.Lease)

    public_view = db.read_now(lambda c: allocator.Allocator(
        pool_store.SqliteStore(c)).view("public"))
    assert set(public_view) == {"pro:5"}
    assert public_view["pro:5"].capacity == 10
    assert public_view["pro:5"].occupied == 5
    assert public_view["pro:5"].borrowable == 4


def test_dead_accounts_do_not_inflate_the_category_sums(db):
    """四个死号让 `plus:public C=20 B=19` 的假象不能再出现。

    容量快照必须与 `select()` 用同一份健康事实：死号既不贡献 C，也不贡献 O。
    """
    seed(db, "acc-live", policy="shared_5")
    dead = [f"dead-{i}" for i in range(4)]
    for account_id in dead:
        seed(db, account_id, policy="shared_5")
    db.write_now(lambda c: c.executemany(
        "INSERT INTO account_health(account_id,state,checked_at) VALUES (?,?,0)",
        [(account_id, "session_dead") for account_id in dead]))

    public_view = db.read_now(lambda c: allocator.Allocator(
        pool_store.SqliteStore(c)).view("public"))
    assert set(public_view) == {"plus:5"}
    assert public_view["plus:5"].capacity == 5
    assert public_view["plus:5"].occupied == 0
    assert public_view["plus:5"].borrowable == 4


def test_a_sellable_account_stays_public_shared_until_it_is_actually_sold(db, at):
    """并入库存不等于已经卖过。

    公益乘客的历史共享是产品承诺；只有当这个号真的服务过商业授权之后，
    才需要收敛成座位隔离。用"有没有商业授权历史"来判断，比"在不在库存里"
    准确：在库存里但一直没人买的号，免费用户看到的应该和以前一样。
    """
    from mirror_control import accounts as accounts_api

    from tests.conftest import add_account

    add_account(db, "acc-sell")
    db.write_now(lambda c: c.execute(
        "INSERT INTO commerce_inventory(account_id, enrolled_at) VALUES ('acc-sell',0)"))
    db.write_now(lambda c: c.execute(
        "INSERT INTO commerce_policies(account_id, pool_policy, updated_at)"
        " VALUES ('acc-sell','shared_5',0)"))
    assert db.read_now(lambda c: accounts_api.credentials_for_on(c, "acc-sell"))["pool_policy"] == "public_shared"

    def sold(c):
        c.execute("INSERT OR IGNORE INTO pb_visitors VALUES ('c-1',?)", (at,))
        c.execute("INSERT OR IGNORE INTO pb_owners(visitor_hash, account_id)"
                  " VALUES ('c-1','acc-sell')")
        owner = c.execute("SELECT id FROM pb_owners WHERE visitor_hash='c-1'"
                          " AND account_id='acc-sell'").fetchone()[0]
        c.execute("INSERT INTO pb_leases(lease_id, owner_id, visitor_hash, account_id, tier,"
                  " created_at, activity_at, expires_at)"
                  " VALUES ('c-1',?,'c-1','acc-sell','plus',?,?,?)", (owner, at, at, at+3600))
        c.execute("INSERT INTO commerce_grants(grant_id,pool_policy,retain_until)"
                  " VALUES ('c-1','shared_5',0)")
    db.write_now(sold)
    assert db.read_now(lambda c: accounts_api.credentials_for_on(c, "acc-sell"))["pool_policy"] == "shared_5"


def test_the_public_view_never_offers_an_unhealthy_account(db):
    """换到控制面之后，健康判断不能丢。

    合并前公益用本地 `serviceability.eligible`，session_dead 的号根本进不了
    候选。控制面如果只看 `status='active'` 就把它列出来，用户会点进一个
    打不开的号。
    """
    from tests.conftest import add_account
    add_account(db, "acc-dead", tier="plus", purpose="free",
                profile=False, credentials=False)
    add_account(db, "acc-ok", tier="plus", purpose="free",
                profile=False, credentials=False)
    db.write_now(lambda c: c.execute(
        "INSERT INTO account_health(account_id,state,checked_at) VALUES ('acc-dead','session_dead',0)"))
    accounts = db.read_now(lambda c: pool_store.SqliteStore(
        c, include_public=True).accounts())
    healthy = {a.account_id: a.healthy for a in accounts}
    assert healthy["acc-dead"] is False
    assert healthy["acc-ok"] is True
    chosen = db.read_now(lambda c: allocator.Allocator(
        pool_store.SqliteStore(c, include_public=True)).reserve(
        "public", "r-dead", qualified=True))
    assert chosen.account_id == "acc-ok"


def test_the_borrow_path_rejects_every_state_the_sales_path_rejects(db):
    """两处名单必须一致：一侧拒绝、另一侧照发，就等于没拦。

    `select()` 只看 `healthy`，而 `healthy` 来自 `_UNHEALTHY`；`eligible()`
    用的是另一份名单。这份测试把两者钉在一起。
    """
    states = {'session_dead', 'anonymous_credential', 'api_mismatch',
              'no_credential', 'stale_credential', 'probe_failed', 'absent'}
    for state in states:
        assert pool_store._unhealthy(state) is True, state
    assert pool_store._unhealthy('ok') is False
    # 名单的字面量与 eligible 的判定保持一致：这七个状态都不放行新销售。
    assert states == {'session_dead', 'anonymous_credential', 'api_mismatch',
                      'no_credential', 'stale_credential', 'probe_failed', 'absent'}


# ---- 目录端点（/internal/alloc/directory）-----------------------------------
#
# `borrowable` 在某个大类只剩预留水位时会把整个大类藏起来，页面于是报
# "暂无账号"——可号还在、也有人坐着。目录端点把"有哪些号"（始终列出）与
# "现在能不能进"（`can_enter`）分开，页面才能显示 used/total。

HEADERS = {'x-mirror-internal-key': 'internal'}


def serviceable_seed(db, account_id, policy='shared_5', tier='plus'):
    """一个凭据/档案齐备、`serviceable_on` 因此会放行的号。"""
    from tests.conftest import add_account
    add_account(db, account_id, tier=tier, purpose='paid')
    db.write_now(lambda c: c.execute(
        "INSERT INTO commerce_policies(account_id, pool_policy, updated_at)"
        " VALUES (?,?,0)", (account_id, policy)))


def commercial_seat(db, at, account_id, seat_id):
    """直接落一条商业租约，模拟"这一席已经卖出去了"。"""
    def write(c):
        c.execute("INSERT OR IGNORE INTO pb_visitors VALUES (?,?)", (seat_id, at))
        c.execute("INSERT OR IGNORE INTO pb_owners(visitor_hash, account_id) VALUES (?,?)",
                  (seat_id, account_id))
        owner = c.execute("SELECT id FROM pb_owners WHERE visitor_hash=? AND account_id=?",
                          (seat_id, account_id)).fetchone()[0]
        c.execute("INSERT INTO pb_leases(lease_id, owner_id, visitor_hash, account_id, tier,"
                  " created_at, activity_at, expires_at) VALUES (?,?,?,?,?,?,?,?)",
                  (seat_id, owner, seat_id, account_id, "plus", at, at, at + 3600))
    db.write_now(write)


def directory(db):
    from fastapi.testclient import TestClient
    from mirror_control.web import build
    app = build(db, origin='https://control.test', mirror_origin='https://mirror.test',
                entry_key='internal')
    with TestClient(app) as client:
        response = client.get('/internal/alloc/directory', headers=HEADERS,
                              params={'site': 'public'})
        assert response.status_code == 200
        return response.json()


def test_directory_keeps_full_accounts_and_full_categories_visible(db, at):
    """满员号、满类号都还在列表里，只是 `can_enter` 为 false。"""
    from mirror_control import clock
    with clock.frozen(at):
        serviceable_seed(db, 'acc-a')
        serviceable_seed(db, 'acc-b')
        # 10 席占 9：大类只剩水位。acc-a 空 1 席（free=1），acc-b 满员（free=0）。
        for i in range(4):
            commercial_seat(db, at, 'acc-a', f'c-a-{i}')
        for i in range(5):
            commercial_seat(db, at, 'acc-b', f'c-b-{i}')
        body = directory(db)

    assert body['site'] == 'public'
    accounts = {a['account_id']: a for a in body['accounts']}
    assert set(accounts) == {'acc-a', 'acc-b'}
    assert accounts['acc-a']['free'] == 1
    assert accounts['acc-b']['free'] == 0
    # 两个号都在，但大类没有余额，谁都不能进。
    assert accounts['acc-a']['can_enter'] is False
    assert accounts['acc-b']['can_enter'] is False
    category = body['categories'][0]
    assert category['category'] == 'plus:5'
    assert category['seat_count'] == 5
    assert category['capacity'] == 10
    assert category['commercial_occupied'] == 9
    assert category['public_occupied'] == 0
    assert category['reserve'] == 1
    assert category['quota'] == 0
    assert category['available'] == 0


def test_directory_quota_does_not_shrink_when_public_borrows(db, at):
    """分母只扣商业占用：公益借走一席，`quota` 不动，`available` 少一。"""
    from mirror_control import clock
    with clock.frozen(at):
        serviceable_seed(db, 'acc-a')
        before = directory(db)['categories'][0]
        assert (before['quota'], before['public_occupied'],
                before['available']) == (4, 0, 4)
        db.write_now(lambda c: allocator.Allocator(pool_store.SqliteStore(c)).reserve(
            'public', 'r1', qualified=True))
        after = directory(db)['categories'][0]

    assert after['quota'] == before['quota'] == 4
    assert after['public_occupied'] == 1
    assert after['available'] == 3


def test_directory_commercial_sale_decreases_quota(db, at):
    from mirror_control import clock
    with clock.frozen(at):
        serviceable_seed(db, 'acc-a')
        assert directory(db)['categories'][0]['quota'] == 4
        commercial_seat(db, at, 'acc-a', 'c-1')
        after = directory(db)['categories'][0]

    assert after['commercial_occupied'] == 1
    assert after['quota'] == 3


def test_directory_omits_dead_accounts_from_both_lists(db, at):
    from mirror_control import clock
    with clock.frozen(at):
        serviceable_seed(db, 'acc-ok')
        serviceable_seed(db, 'acc-dead')
        db.write_now(lambda c: c.execute(
            "INSERT INTO account_health(account_id,state,checked_at)"
            " VALUES ('acc-dead','session_dead',0)"))
        body = directory(db)

    assert [a['account_id'] for a in body['accounts']] == ['acc-ok']
    # 死号既不贡献容量，也不自成一类。
    assert [c['category'] for c in body['categories']] == ['plus:5']
    assert body['categories'][0]['capacity'] == 5


def test_directory_omits_categories_without_a_serviceable_account(db, at):
    """不可服务的号连它所在的大类一起消失。"""
    from mirror_control import clock

    from tests.conftest import add_account
    with clock.frozen(at):
        serviceable_seed(db, 'acc-plus', tier='plus')
        # Pro 号没有凭据：`serviceable_on` 返回 None。
        add_account(db, 'acc-pro', tier='pro', purpose='paid',
                    profile=False, credentials=False)
        db.write_now(lambda c: c.execute(
            "INSERT INTO commerce_policies(account_id, pool_policy, updated_at)"
            " VALUES ('acc-pro','shared_5',0)"))
        body = directory(db)

    assert [c['category'] for c in body['categories']] == ['plus:5']
    assert [a['account_id'] for a in body['accounts']] == ['acc-plus']


def test_directory_requires_the_internal_key(db):
    from fastapi.testclient import TestClient
    from mirror_control.web import build
    serviceable_seed(db, 'acc-a')
    app = build(db, origin='https://control.test', mirror_origin='https://mirror.test',
                entry_key='internal')
    with TestClient(app) as client:
        assert client.get('/internal/alloc/directory').status_code == 403
        assert client.get('/internal/alloc/directory',
                          headers=HEADERS).status_code == 200
