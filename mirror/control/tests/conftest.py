from __future__ import annotations

import pytest
from mirror_control import clock
from mirror_control.db import Db


@pytest.fixture
def db(tmp_path):
    db=Db(tmp_path/'mirror.sqlite3');db.migrate()
    yield db
    db.close()
def add_account(db: Db, account_id: str = "acc-1", tier: str = "plus",
                purpose: str = "paid", status: str = "active",
                egress_id: str | None = None, at: int | None = None, profile: bool = True, credentials: bool = True) -> str:
    """把一个上游号放进池子。

    多号之后**没有号就什么都买不了**——分座的第一步是挑一个号，而池子是空的。
    所以凡是走到「下单」的测试都要先放一个号进来，这个函数就是那一步。
    """
    from mirror_control import accounts
    result = db.write_now(lambda c: accounts.add_on(
        c, account_id, tier=tier, purpose=purpose, status=status,
        egress_id=egress_id, at=at))
    if profile:
        profile_account(db, account_id)
        if credentials:
            db.write_now(lambda c: accounts.put_credentials_on(c, account_id, session_token="synthetic-fixture"))
    return result


def profile_account(db, account_id):
    """Explicit synthetic identity for fixtures that serve credentials."""
    from mirror_control.identity import virtual_profile
    profile = virtual_profile(account_id, "UTC")
    db.write_now(lambda c: c.execute("UPDATE accounts SET client_profile=? WHERE account_id=?", (profile.as_json(), account_id)))
    route_account(db,account_id)


def route_account(db,account_id):
    """Synthetic verified inventory for allocation/business fixtures.

    A route alone is not sellable. Seed the approved identity, current runtime
    observation and verified binding explicitly; tests for unverified mappings
    and direct legacy service construct those states themselves.
    """
    from mirror_control import slot_observability as snapshots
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

@pytest.fixture
def at():
    return 1767225600
