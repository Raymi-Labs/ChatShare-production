"""数据迁移（方案第 2 章 / PRD 11 Q88）的规则层测试。

全部离线：老库是这里现搭的一张迷你 SQLite，到期时间由一个**假的 `ExpirySource`**
给（真实现 `V1Probe` 要 import 整个老项目，测试不碰它）。新库由迁移脚本自己建。

测的是规则，不是那份生产副本 —— 生产副本只在演练报告里出现一次。
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import sqlite3
import sys

import pytest

V2_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
SCRIPTS = V2_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from chatshare.commerce import credits, entitlements as ent_mod  # noqa: E402


def _load_migration():
    """按路径加载 `scripts/migrate_from_v1.py`（scripts 不是包）。"""
    if "migrate_from_v1" in sys.modules:
        return sys.modules["migrate_from_v1"]
    spec = importlib.util.spec_from_file_location(
        "migrate_from_v1", SCRIPTS / "migrate_from_v1.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["migrate_from_v1"] = module
    spec.loader.exec_module(module)
    return module


MIG = _load_migration()

# 迁移时刻钉住，所有断言都对着这个数。
AT = 1_790_600_000
DAY = 86400

USER = "u" + "1" * 31
PAID = "u" + "2" * 31
OTHER = "u" + "3" * 31

V1_SCHEMA = """
CREATE TABLE user_auth(email TEXT PRIMARY KEY, password_hash TEXT, seed TEXT, tier_id TEXT,
                       status TEXT, pw_version INTEGER, created_at INTEGER, updated_at INTEGER,
                       deletion_requested_at INTEGER, deletion_due_at INTEGER, user_id TEXT);
CREATE TABLE orders(order_id TEXT PRIMARY KEY, email TEXT, tier_id TEXT, amount TEXT,
                    status TEXT, expires_at INTEGER, created_at INTEGER, updated_at INTEGER,
                    payment_provider TEXT, payment_method TEXT, currency TEXT,
                    amount_minor INTEGER, duration_seconds INTEGER, snapshot_tier TEXT,
                    snapshot_density TEXT, snapshot_seat_count INTEGER, catalog_version INTEGER,
                    service_start_at INTEGER, verified_paid_at INTEGER,
                    payment_time_source TEXT, activation_status TEXT);
CREATE TABLE user_entitlements(entitlement_id TEXT PRIMARY KEY, user_id TEXT, tier TEXT,
                               account_id TEXT, delivery_state TEXT);
CREATE TABLE entitlement_seats(entitlement_id TEXT, account_id TEXT, source_order_id TEXT,
                               density TEXT, generation INTEGER, released INTEGER);
CREATE TABLE entitlement_orders(order_id TEXT, entitlement_id TEXT, source_email TEXT,
                                source_plan TEXT, invalidated INTEGER);
CREATE TABLE conversations(conv_id TEXT PRIMARY KEY, seed TEXT, account TEXT, title TEXT,
                           create_time TEXT, update_time TEXT, is_archived INTEGER,
                           is_visible INTEGER);
CREATE TABLE accounts(token TEXT PRIMARY KEY, token_type TEXT, plan_type TEXT, real_email TEXT,
                      nickname TEXT, status TEXT, proxy_name TEXT, proxy_url TEXT,
                      group_name TEXT, impersonate TEXT, user_agent TEXT, note TEXT,
                      refresh_info TEXT, fingerprint TEXT, last_health_check INTEGER,
                      created_at INTEGER, updated_at INTEGER, account_id TEXT,
                      credential_version INTEGER);
CREATE TABLE proxies(name TEXT, proxy_url TEXT, group_size INTEGER, created_at INTEGER);
CREATE TABLE payment_receipts(provider TEXT, transaction_id TEXT, order_id TEXT,
                              amount_minor INTEGER, currency TEXT, paid_at INTEGER,
                              time_source TEXT, payment_status TEXT, received_at INTEGER,
                              materializes_window INTEGER, projected_start_at INTEGER,
                              projected_expires_at INTEGER);
CREATE TABLE admin_entitlement_operations(operation_id TEXT PRIMARY KEY, payload TEXT,
                                          result TEXT, order_id TEXT, action TEXT,
                                          status TEXT, created_at INTEGER, updated_at INTEGER);
CREATE TABLE promotion_campaigns(id TEXT PRIMARY KEY, name TEXT, code TEXT, status TEXT,
                                 starts_at INTEGER, ends_at INTEGER, max_claims INTEGER,
                                 created_at INTEGER, rules_json TEXT, eligibility_group TEXT,
                                 audience TEXT, public INTEGER, source_label TEXT,
                                 source_url TEXT, source TEXT);
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE vehicle_sizes(account_id TEXT, seat_count INTEGER);
"""


class FakeProbe:
    """假的到期时间来源：直接给一张表。

    真实现是老项目的 `utils.entitlements.tier_expiry`；这里把它替换掉，
    测试才能离线、并且能造出「订单 30 天、实际 40 天」这种生产上难复现的形状。
    """

    def __init__(self, expiries: dict[tuple[str, str], int] | None = None,
                 eids: tuple[str, ...] = ("free", "promotion-plus")) -> None:
        self.expiries = expiries or {}
        self.eids = eids

    def __enter__(self) -> "FakeProbe":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def tier_expiry(self, email: str, tier: str, now: int) -> int | None:
        return self.expiries.get((email, tier))

    def retention_days(self, sub_days: int) -> int:
        return {7: 1, 30: 3, 90: 6}.get(sub_days, min(sub_days // 7, 15))

    def owner_eids(self) -> tuple[str, ...]:
        return self.eids


# ---------------------------------------------------------------- 造数据

def build_v1(path: pathlib.Path) -> pathlib.Path:
    conn = sqlite3.connect(path)
    conn.executescript(V1_SCHEMA)
    conn.executemany(
        "INSERT INTO user_auth(email, password_hash, seed, tier_id, status, pw_version,"
        " created_at, updated_at, user_id) VALUES (?,?,?,NULL,?,?,?,?,?)",
        [
            ("free@example.com", "pbkdf2_sha256$1$a$b", "seed-free", "active", 1, AT - 900, AT, USER),
            ("paid@example.com", "pbkdf2_sha256$1$a$b", "seed-paid", "active", 2, AT - 800, AT, PAID),
            ("unverified@example.com", "pbkdf2_sha256$1$a$b", "seed-unv", "unverified", 1,
             AT - 700, AT, OTHER),
        ])
    # 付费用户：商品写的是 30 天，实际到期 40 天（加赠 10 天，订单本身看不出来）。
    conn.execute(
        "INSERT INTO orders(order_id, email, tier_id, amount, status, expires_at, created_at,"
        " updated_at, payment_provider, payment_method, currency, amount_minor,"
        " duration_seconds, snapshot_tier, snapshot_density, snapshot_seat_count,"
        " catalog_version, service_start_at, verified_paid_at, payment_time_source)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("ord_paid_1", "paid@example.com", "launch-202609-plus-5p-30d", "31", "paid",
         AT + 40 * DAY, AT - 800, AT, "epay", "alipay", "CNY", 3100, 30 * DAY, "plus",
         "shared", 5, 1, AT - 800, AT - 800, "provider_query"))
    # 付费的判据之一是「有已验证的支付凭证」，不是「订单写着 paid」。
    conn.execute(
        "INSERT INTO payment_receipts(provider, transaction_id, order_id, amount_minor,"
        " paid_at, received_at) VALUES ('epay','txn-paid-1','ord_paid_1',3100,?,?)",
        (AT - 800, AT - 800))
    # 免费用户：一笔没有支付凭证的测试订单，过期状态。
    conn.execute(
        "INSERT INTO orders(order_id, email, tier_id, amount, status, expires_at, created_at,"
        " updated_at, snapshot_tier, snapshot_density, snapshot_seat_count, duration_seconds)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("ord_free_1", "free@example.com", "plus-shared-1m", "39", "expired", AT - DAY,
         AT - 30 * DAY, AT, "plus", "shared", 3, 30 * DAY))
    conn.execute("INSERT INTO user_entitlements VALUES (?,?,?,NULL,?)",
                 ("ent_paid", PAID, "plus", "pending"))
    conn.execute("INSERT INTO entitlement_seats VALUES (?,?,?,?,?,0)",
                 ("ent_paid", "acct_paid", "ord_paid_1", "shared", 2))
    conn.execute("INSERT INTO entitlement_orders VALUES (?,?,?,?,0)",
                 ("ord_paid_1", "ent_paid", "paid@example.com", "launch-202609-plus-5p-30d"))
    conn.execute(
        "INSERT INTO admin_entitlement_operations(operation_id, payload, order_id, action,"
        " status, created_at) VALUES (?,?,?,?,?,?)",
        ("ops:op1", json.dumps({"action": "compensate", "extra_seconds": 7 * DAY,
                                "reason": "运营补发 7 天"}), "ord_paid_1",
         "compensate", "completed", AT - 700))
    conn.execute(
        "INSERT INTO accounts(token, token_type, plan_type, status, proxy_url, created_at,"
        " updated_at, account_id) VALUES (?,?,?,?,?,?,?,?)",
        ("sess-paid-token", "SessionToken", "plus", "healthy",
         "socks5h://u:p@10.0.0.1:1080", AT - 1000, AT, "acct_paid"))
    conn.execute(
        "INSERT INTO accounts(token, token_type, plan_type, status, proxy_url, created_at,"
        " updated_at, account_id) VALUES (?,?,?,?,?,?,?,?)",
        ("sess-free-token", "SessionToken", "free", "healthy", None, AT - 1000, AT, "acct_free"))
    conn.execute("INSERT INTO vehicle_sizes VALUES ('acct_paid', 5)")
    # 归属键：付费用户走 chat:sha256(user_id:entitlement_id)。
    paid_key = MIG.chat_owner_key(PAID, "ent_paid")
    conn.executemany(
        "INSERT INTO conversations VALUES (?,?,?,?,?,?,0,1)",
        [
            ("conv-ok", paid_key, "acct_paid", "能对上号的", "2026-09-01T00:00:00Z",
             "2026-09-01T00:00:01Z"),
            ("conv-rotated", paid_key, "sess-already-rotated", "轮换掉的旧凭据",
             "2026-09-02T00:00:00Z", "2026-09-02T00:00:01Z"),
            ("conv-empty", paid_key, "", "空号", "2026-09-03T00:00:00Z",
             "2026-09-03T00:00:01Z"),
            ("conv-token", paid_key, "sess-paid-token", "记的是当前凭据",
             "2026-09-04T00:00:00Z", "2026-09-04T00:00:01Z"),
            ("conv-orphan", "seed-not-anybody", "acct_paid", "孤儿 seed",
             "2026-09-05T00:00:00Z", "2026-09-05T00:00:01Z"),
        ])
    conn.execute("INSERT INTO meta VALUES ('chat.free-access.v1:" + USER + "', ?)",
                 (json.dumps({"account_id": "acct_free", "generation": 1}),))
    conn.execute(
        "INSERT INTO promotion_campaigns(id, name, code, status, created_at, source)"
        " VALUES ('c1','测试活动','QQTEST','active',?, 'campaign')", (AT - 500,))
    conn.commit()
    conn.close()
    return path


# 老系统物化的服务窗口从付款那一刻起算（AT - 800），不是从迁移时刻起算。
PAID_START = AT - 800
PAID_EXPIRY = PAID_START + 40 * DAY


def build_probe() -> FakeProbe:
    # 生产上那位 40 天的用户：订单写的是 30 天，老系统算出来 40 天
    # （首购加赠 3 天 + 运营补发的 7 天）。
    return FakeProbe({("paid@example.com", "plus"): PAID_EXPIRY})


@pytest.fixture
def v1(tmp_path) -> pathlib.Path:
    return build_v1(tmp_path / "v1.db")


def run(v1_path: pathlib.Path, tmp_path: pathlib.Path, *, probe=None, fresh=True,
        target=None):
    target = target or (tmp_path / "v2.db")
    return MIG.run_migration(source=v1_path, target=target, at=AT,
                             probe=probe or build_probe(), fresh=fresh,
                             log=lambda _line: None), target


def read(db_path: pathlib.Path, sql: str, args=()):
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


# ---------------------------------------------------------------- 2.6 第一条

def test_到期时间原样搬不重算(v1, tmp_path):
    """老系统的 40 天不许被「订单 30 天」重算掉。"""
    ctx, target = run(v1, tmp_path)
    rows = read(target, "SELECT * FROM entitlements")
    assert len(rows) == 1
    assert rows[0]["ends_at"] == PAID_EXPIRY            # 老值原样
    assert rows[0]["ends_at"] != PAID_START + 30 * DAY  # 不是按订单天数算的


def test_订单流水能重算出同一个到期时间(v1, tmp_path):
    """ends_at 变了必须能逐笔解释：订单 + 补时重算要和它一模一样。

    这是「以后一次退款不会把它算回 30 天」的保证。
    """
    ctx, target = run(v1, tmp_path)
    conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        replay = ent_mod.replay_on(conn, "ent_paid")
        row = conn.execute("SELECT ends_at FROM entitlements WHERE entitlement_id='ent_paid'"
                           ).fetchone()
        assert replay.ends_at == row["ends_at"] == PAID_EXPIRY
        kinds = [step.kind for step in replay.steps]
        assert kinds == ["order", "compensation"]
    finally:
        conn.close()


def test_真实存在的运营补时原样搬入并保留原因(v1, tmp_path):
    """7 天不是我们的猜测，是老库 admin_entitlement_operations 里的一条记录。"""
    ctx, target = run(v1, tmp_path)
    comps = read(target, "SELECT * FROM compensations ORDER BY id")
    assert [c["seconds"] for c in comps] == [7 * DAY]
    assert "运营补发 7 天" in comps[0]["detail"]
    assert comps[0]["actor"] == "migration:v1"


def test_到期时间差不缩水_老系统给少了也不自己加(v1, tmp_path):
    """老系统没给的部分不补：多出来的天数要如实扣回，否则 replay 对不上。"""
    probe = FakeProbe({("paid@example.com", "plus"): PAID_START + 30 * DAY})  # 老值只有 30 天
    ctx, target = run(v1, tmp_path, probe=probe)
    conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT ends_at FROM entitlements").fetchone()
        assert row["ends_at"] == PAID_START + 30 * DAY
        replay = ent_mod.replay_on(conn, "ent_paid")
        assert replay.ends_at == PAID_START + 30 * DAY
        # 订单 30 天 + 新系统的首购加赠 3 天 + 老库的运营补时 7 天 = 40 天，
        # 但老库算出来只有 30 天 —— 差额 10 天如实扣回，不自己加。
        assert [s.delta_seconds for s in replay.steps] == [33 * DAY, -10 * DAY, 7 * DAY]
        assert sum(s.delta_seconds for s in replay.steps) == 30 * DAY
    finally:
        conn.close()


# ---------------------------------------------------------------- 2.6 第二条

def test_换过号的人本属号取当前坐的号(v1, tmp_path):
    """老库席位代次 = 2（换过号），本属号只能是迁移那一刻坐的这个。"""
    ctx, target = run(v1, tmp_path)
    row = read(target, "SELECT * FROM entitlements")[0]
    assert row["home_account_id"] == "acct_paid"
    seat = read(target, "SELECT * FROM seats")[0]
    assert seat["account_id"] == "acct_paid" and seat["state"] == "active"


def test_不重建换号历史_只落一行席位(v1, tmp_path):
    ctx, target = run(v1, tmp_path)
    assert len(read(target, "SELECT * FROM seats")) == 1
    assert not read(target, "SELECT * FROM swap_records")


# ---------------------------------------------------------------- 2.6 第三条

def test_对不上号的对话标为不可用(v1, tmp_path):
    ctx, target = run(v1, tmp_path)
    modes = {r["conv_id"]: r["mode"] for r in read(target, "SELECT * FROM conversations")}
    assert modes["conv-ok"] == "writable"
    assert modes["conv-token"] == "writable"        # 记的是当前凭据，能还原成号
    assert modes["conv-rotated"] == "unavailable"   # 已轮换的旧凭据
    assert modes["conv-empty"] == "unavailable"     # 空值


def test_不可用的对话不指向任何号也不留凭据(v1, tmp_path):
    ctx, target = run(v1, tmp_path)
    rows = read(target, "SELECT * FROM conversations WHERE mode='unavailable'")
    assert {r["conv_id"] for r in rows} == {"conv-rotated", "conv-empty"}
    for row in rows:
        assert row["account_id"] == ""              # 不指向任何号
        # 老凭据原文没有落库（sess-already-rotated 是那条记录列里的凭据串）
        assert "sess-already-rotated" not in json.dumps(row)


def test_归属键对不上的对话不硬塞给谁(v1, tmp_path):
    """孤儿 seed 挂不到人名下 —— 不猜，记进备注。"""
    ctx, target = run(v1, tmp_path)
    ids = {r["conv_id"] for r in read(target, "SELECT * FROM conversations")}
    assert "conv-orphan" not in ids
    assert any(n["code"] == "conversation_owner_unknown" for n in ctx.notes)


# ---------------------------------------------------------------- 幂等与中断

def _snapshot(target: pathlib.Path) -> dict[str, int]:
    tables = ["users", "orders", "payment_receipts", "entitlements", "seats",
              "compensations", "conversations", "credit_entries", "accounts",
              "state_cards", "account_credentials", "egress", "promo_codes",
              "free_mounts", "offers"]
    return {t: len(read(target, f"SELECT * FROM {t}")) for t in tables}


def test_同一份老库跑两次结果一样(v1, tmp_path):
    ctx1, target = run(v1, tmp_path)
    before = _snapshot(target)
    # 第二次用 --fresh，把所有阶段重跑一遍（不是靠检查点跳过）。
    ctx2, _ = run(v1, tmp_path, fresh=True, target=target)
    assert _snapshot(target) == before
    assert ctx2.counts["credits"]["credits_granted"] == ctx1.counts["credits"]["credits_granted"]


def test_中断后重跑不重复(v1, tmp_path):
    """跑到一半崩了：检查点里已完成的阶段跳过，剩下的补上，行数不翻倍。"""
    target = tmp_path / "v2.db"
    state = tmp_path / "v2.db.migration-state.json"
    ctx, _ = run(v1, tmp_path, target=target)
    before = _snapshot(target)

    # 人为把检查点倒回「conversations 之前」，模拟那之后崩掉。
    data = json.loads(state.read_text())
    for phase in ("conversations", "credits", "promo", "free_mounts"):
        data["phases"].pop(phase, None)
    state.write_text(json.dumps(data))

    ctx2, _ = run(v1, tmp_path, target=target, fresh=False)
    assert _snapshot(target) == before
    assert ctx2.counts["conversations"]["conversations"] == ctx.counts["conversations"]["conversations"]


def test_换了源数据检查点会拦住(v1, tmp_path):
    target = tmp_path / "v2.db"
    run(v1, tmp_path, target=target)
    other = build_v1(tmp_path / "v1-other.db")
    other.write_bytes(other.read_bytes() + b"\x00")     # 体积变了
    with pytest.raises(SystemExit):
        MIG.run_migration(source=other, target=target, at=AT, probe=build_probe(),
                          log=lambda _line: None)


# ---------------------------------------------------------------- Q88

def test_非付费用户每人10次7天(v1, tmp_path):
    ctx, target = run(v1, tmp_path)
    for uid in (USER, OTHER):
        rows = read(target, "SELECT * FROM credit_entries WHERE user_id=?", (uid,))
        assert len(rows) == 1
        assert rows[0]["amount"] == 10
        assert rows[0]["source"] == credits.MIGRATE
        assert rows[0]["expires_at"] == AT + 7 * DAY


def test_付费用户不领迁移体验次数(v1, tmp_path):
    ctx, target = run(v1, tmp_path)
    assert read(target, "SELECT * FROM credit_entries WHERE user_id=?", (PAID,)) == []


def test_没有人被当错身份(v1, tmp_path):
    ctx, target = run(v1, tmp_path)
    assert ctx.paid_users == {PAID}
    holders = {r["user_id"] for r in read(target, "SELECT * FROM entitlements")}
    assert holders == {PAID}


def test_老的未验证用户不丢(v1, tmp_path):
    """unverified 在新 schema 里没有对应值（缺项），迁成 active 并记一笔。"""
    ctx, target = run(v1, tmp_path)
    row = read(target, "SELECT status FROM users WHERE user_id=?", (OTHER,))[0]
    assert row["status"] == "active"
    assert any(n["code"] == "user_status_unverified" for n in ctx.notes)


def test_没有支付凭证的订单不算付费(v1, tmp_path):
    """免费用户那笔 expired 测试订单不该让他变成付费用户。"""
    ctx, target = run(v1, tmp_path)
    orders = read(target, "SELECT * FROM orders WHERE order_id='ord_free_1'")[0]
    assert orders["status"] == "closed"
    assert orders["entitlement_id"] is None


def test_有凭证却不是已付款会被拦下(v1, tmp_path):
    """两种事实打架时不猜：记成冲突，让对账判失败。"""
    conn = sqlite3.connect(v1)
    conn.execute("UPDATE orders SET status='expired' WHERE order_id='ord_paid_1'")
    conn.commit()
    conn.close()
    ctx, target = run(v1, tmp_path)
    assert any(c["code"] == "order_receipt_status_conflict" for c in ctx.conflicts)


# ---------------------------------------------------------------- 其余映射

def test_订单金额一分不差(v1, tmp_path):
    ctx, target = run(v1, tmp_path)
    row = read(target, "SELECT * FROM orders WHERE order_id='ord_paid_1'")[0]
    assert row["amount_minor"] == 3100
    assert row["offer_id"] == "plus-5-30d"      # 老编号 launch-202609-plus-5p-30d 映射过来
    assert row["entitlement_id"] == "ent_paid"
    assert row["hold_account_id"] == "acct_paid"


def test_老编号到新编号的映射(v1, tmp_path):
    assert MIG.offers.make_offer_id("plus", 5, 30) == "plus-5-30d"


def test_活动码以停用状态迁入(v1, tmp_path):
    ctx, target = run(v1, tmp_path)
    codes = read(target, "SELECT * FROM promo_codes")
    assert [c["code"] for c in codes] == ["QQTEST"]
    assert codes[0]["active"] == 0


def test_Free挂载照搬(v1, tmp_path):
    ctx, target = run(v1, tmp_path)
    mounts = read(target, "SELECT * FROM free_mounts")
    assert [(m["user_id"], m["account_id"]) for m in mounts] == [(USER, "acct_free")]


def test_不支持的档位号跳过并记明(v1, tmp_path):
    conn = sqlite3.connect(v1)
    conn.execute("INSERT INTO accounts(token, token_type, plan_type, status, created_at,"
                 " account_id) VALUES ('sess-x','SessionToken','prolite','healthy',?,"
                 " 'acct_prolite')", (AT,))
    conn.commit()
    conn.close()
    ctx, target = run(v1, tmp_path)
    assert "acct_prolite" not in {r["account_id"] for r in read(target, "SELECT * FROM accounts")}
    assert any(n["code"] == "account_plan_unsupported" for n in ctx.notes)


def test_老库缺表也能跑(v1, tmp_path):
    """演练副本缺表是常态（这份 9/20 副本就没有 promotion_purchase_bonuses）。"""
    conn = sqlite3.connect(v1)
    conn.execute("DROP TABLE vehicle_sizes")
    conn.execute("DROP TABLE proxies")
    conn.commit()
    conn.close()
    ctx, target = run(v1, tmp_path)
    assert len(read(target, "SELECT * FROM entitlements")) == 1
