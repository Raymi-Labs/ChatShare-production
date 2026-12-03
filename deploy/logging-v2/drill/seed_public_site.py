#!/usr/bin/env python3
"""Isolated public-benefit stack for the M5 rollback drill: seed a NEW public site
database with one synthetic account (no real account, no real upstream).

Runs inside the public site image (`chatshare-public-site:<rev>`) with
PYTHONPATH=/app, against an empty state dir mounted at /state. The account's
egress points at the loopback-only proxy, which forwards only to the local fake
upstream. Prints counts only.

Refuses unless both origins are the isolated `*.lv2drill.invalid` names.
"""
import json
import os
import time

ORIGIN = os.environ["CARPOOL_ORIGIN"]
MIRROR = os.environ["CARPOOL_MIRROR_ORIGIN"]
ALLOWED = {"https://site.lv2drill.invalid", "https://mirror.lv2drill.invalid"}
if {ORIGIN, MIRROR} != ALLOWED:
    raise SystemExit("refusing: origins must be the isolated *.lv2drill.invalid names")
PROXY = os.environ.get("DRILL_PROXY", "http://127.0.0.1:18973")
ACCOUNT = "lv2drill-plus-1"

from carpool import accounts, clock  # noqa: E402
from carpool import slot_observability as snapshots  # noqa: E402
from carpool.db import Db  # noqa: E402
from carpool.identity import virtual_profile  # noqa: E402
from carpool.public_environment import initialize  # noqa: E402

path = initialize("/public-state", ORIGIN, MIRROR)
db = Db(path)
db.migrate()
now = clock.now()


def seed(c):
    if c.execute("SELECT 1 FROM accounts WHERE account_id=?", (ACCOUNT,)).fetchone():
        return False
    c.execute("INSERT INTO egress(egress_id,url,state,created_at,exit_ip,timezone) "
              "VALUES ('lv2drill-egress',?,'active',?,'192.0.2.10','UTC')", (PROXY, now))
    accounts.add_on(c, ACCOUNT, tier="plus", purpose="paid", status="active",
                    egress_id="lv2drill-egress", at=now)
    profile = virtual_profile(ACCOUNT, "UTC")
    c.execute("UPDATE accounts SET client_profile=?, slot_id='lv2drill-vm', slot_state='ready', "
              "client_egress_id='lv2drill-egress' WHERE account_id=?", (profile.as_json(), ACCOUNT))
    accounts.put_credentials_on(c, ACCOUNT, session_token="synthetic-isolated-only")
    return True


def refresh(c):
    data = snapshots.normalize({"id": "lv2drill-vm", "status": "running", "schedulable": True,
                                "timezone": "UTC"}, proxy={"exit_ip": "192.0.2.10", "timezone": "UTC"})
    snapshots.save_on(c, data, clock.now(), egress_id="lv2drill-egress",
                      tiers=["free", "plus", "pro"], chrome_ready=True)


created = db.write_now(seed)
db.write_now(refresh)
from carpool import public_benefit as pb  # noqa: E402
cap = db.read_now(lambda c: pb.capacity_on(c, clock.now()))
creds = db.read_now(lambda c: accounts.credentials_for_on(c, ACCOUNT))
db.close()
print(json.dumps({"created": created, "capacity_plus": cap.get("plus"),
                  "credentials_served": bool(creds), "proxy_is_loopback": (creds or {}).get("proxy") == PROXY}))
