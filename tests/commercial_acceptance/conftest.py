"""Independent acceptance fixtures: synthetic accounts, never real credentials."""
import importlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'mirror' / 'control'))
sys.path.insert(0, str(ROOT / 'site'))

@pytest.fixture
def commerce():
    return importlib.import_module('mirror_control.commerce')

@pytest.fixture
def now():
    return 1793000000

@pytest.fixture
def mirror_db(tmp_path, now):
    from mirror_control import accounts, clock
    from mirror_control import slot_observability as snapshots
    from mirror_control.db import Db
    from mirror_control.identity import virtual_profile
    db = Db(tmp_path / 'mirror.sqlite3')
    db.migrate()
    def seed(c):
        c.execute("INSERT INTO egress(egress_id,url,state,created_at,exit_ip,timezone) VALUES ('test-egress','socks5h://proxy.test:1080','active',?,'192.0.2.1','UTC')", (now,))
        data = snapshots.normalize({'id':'test-slot','status':'running','schedulable':True,'timezone':'UTC'}, proxy={'exit_ip':'192.0.2.1','timezone':'UTC'})
        snapshots.save_on(c, data, now, egress_id='test-egress', tiers=['plus','pro'], chrome_ready=True)
        for name, tier in [('five','plus'), ('three','plus'), ('one','plus'), ('pro-five','pro')]:
            accounts.add_on(c,name,tier=tier,purpose='paid',status='active',egress_id='test-egress',at=now)
            accounts.put_credentials_on(c,name,session_token='synthetic-not-a-real-token')
            c.execute("UPDATE accounts SET slot_id='test-slot',slot_state='ready',client_egress_id=egress_id,client_profile=? WHERE account_id=?", (virtual_profile(name,'UTC').as_json(),name))
    with clock.frozen(now):
        db.write_now(seed)
    yield db
    db.close()


@pytest.fixture
def refresh_slot_observation():
    """Model a fresh successful inventory observation after a virtual time jump.

    Do not change production TTL or forge lease times. Only the synthetic slot's
    observed state is re-saved through the real observation ingestion boundary.
    """
    from mirror_control import slot_observability as snapshots
    def refresh(db, at):
        data = snapshots.normalize(
            {'id':'test-slot','status':'running','schedulable':True,'timezone':'UTC'},
            proxy={'exit_ip':'192.0.2.1','timezone':'UTC'},
        )
        db.write_now(lambda c: snapshots.save_on(
            c, data, at, egress_id='test-egress', tiers=['plus','pro'], chrome_ready=True,
        ))
    return refresh
