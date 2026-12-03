"""测试用的库和夹具。"""
from __future__ import annotations

import pytest
from carpool.db import Db
from carpool.offers import sync_on

from carpool import clock


@pytest.fixture(autouse=True)
def clean_limits():
    """每个测试都从一张空的频率限制表开始。

    限制器是**进程内的单例**（`limits.limiter`），所以它天然跨测试累积：
    前面几条测试注册过的那个 IP，到了这一条里就是「已经注册过 5 次」。
    不清理的话，被验的不是业务规则，而是**测试的执行顺序**——
    换一个顺序跑就红，这种红是最难查的一类。

    顺带也是真机的诚实：真机上每个来源都是新的，测试不该造出一个
    「所有人都在同一个 IP 下」的世界。
    """
    from carpool import limits
    limits.limiter = limits.Limiter()
    yield
    limits.limiter = limits.Limiter()


@pytest.fixture
def db(tmp_path) -> Db:
    database = Db(tmp_path / "t.db")
    database.migrate()
    database.write_now(sync_on)
    yield database
    database.close()


@pytest.fixture
def at() -> int:
    """一个固定的「现在」，让所有时间断言都能手算。

    2026-01-01 00:00:00 UTC。选一个整数日界是为了出错时能一眼看出
    「差了多少天」。
    """
    return 1767225600


def make_user(db: Db, email: str = "a@example.com") -> str:
    from carpool import users
    return db.write_now(lambda c: users.create_on(c, email, "pw", at=clock.now()))


def add_account(db: Db, account_id: str = "acc-1", tier: str = "plus",
                purpose: str = "paid", status: str = "active",
                egress_id: str | None = None, at: int | None = None, profile: bool = True, credentials: bool = True) -> str:
    """把一个上游号放进池子。

    多号之后**没有号就什么都买不了**——分座的第一步是挑一个号，而池子是空的。
    所以凡是走到「下单」的测试都要先放一个号进来，这个函数就是那一步。
    """
    from carpool import accounts
    result = db.write_now(lambda c: accounts.add_on(
        c, account_id, tier=tier, purpose=purpose, status=status,
        egress_id=egress_id, at=at))
    if profile:
        profile_account(db, account_id)
        if credentials:
            db.write_now(lambda c: accounts.put_credentials_on(c, account_id, session_token="synthetic-fixture"))
    return result


def add_public_account(db: Db, account_id: str = "acc-1", tier: str = "plus",
                       purpose: str = "paid", status: str = "active",
                       egress_id: str | None = None, at: int | None = None,
                       profile: bool = True, credentials: bool = True) -> str:
    """``add_account`` plus the fresh health row public admission now requires.

    Public eligibility refuses an account with no health observation, so a
    fixture that expects to be offered must look like an account the public
    health loop has just probed. Health-loop tests keep using ``add_account``
    because they assert scheduling from an empty table.
    """
    result = add_account(db, account_id, tier=tier, purpose=purpose, status=status,
                         egress_id=egress_id, at=at, profile=profile,
                         credentials=credentials)
    stamp = clock.now() if at is None else at
    db.write_now(lambda c: c.execute(
        "INSERT INTO account_health(account_id,state,checked_at,next_due_at) VALUES (?,'ok',?,?) "
        "ON CONFLICT(account_id) DO UPDATE SET state='ok',checked_at=excluded.checked_at,"
        "next_due_at=excluded.next_due_at",
        (account_id, stamp, stamp + 2 * 3600)))
    return result


def profile_account(db, account_id):
    """Explicit synthetic identity for fixtures that serve credentials."""
    from carpool.identity import virtual_profile
    profile = virtual_profile(account_id, "UTC")
    db.write_now(lambda c: c.execute("UPDATE accounts SET client_profile=? WHERE account_id=?", (profile.as_json(), account_id)))
    route_account(db,account_id)


def route_account(db,account_id):
    """Synthetic verified inventory for allocation/business fixtures.

    A route alone is not sellable. Seed the approved identity, current runtime
    observation and verified binding explicitly; tests for unverified mappings
    and direct legacy service construct those states themselves.
    """
    from carpool import slot_observability as snapshots
    def route(c):
        c.execute("INSERT OR IGNORE INTO egress(egress_id,url,state,created_at,exit_ip,timezone) VALUES ('g-fixture-slot','socks5h://proxy.test:1080','active',0,'192.0.2.1','UTC')")
        c.execute("UPDATE accounts SET slot_id=CASE WHEN slot_id='' THEN 'fixture-vm' ELSE slot_id END,egress_id=COALESCE(egress_id,'g-fixture-slot') WHERE account_id=?",(account_id,))
        account=c.execute('SELECT * FROM accounts WHERE account_id=?',(account_id,)).fetchone()
        # Custom routes belong to the fixture that supplied them.
        if account['slot_id']=='fixture-vm' and account['egress_id']=='g-fixture-slot':
            data=snapshots.normalize({'id':'fixture-vm','status':'running','schedulable':True,
                'timezone':'UTC'},proxy={'exit_ip':'192.0.2.1','timezone':'UTC'})
            snapshots.save_on(c,data,clock.now(),egress_id='g-fixture-slot',
                tiers=['free','plus','pro'],chrome_ready=True)
            c.execute("UPDATE accounts SET slot_state='ready',client_egress_id=egress_id WHERE account_id=?",(account_id,))
    db.write_now(route)
