"""M5 drill: seed the DRILL control database (from simulator/seed_sim_control.py). Run inside a one-off control
container whose /state is the empty /home/ubuntu/lv2drill/commercial/control-state.

Creates exactly one synthetic account served by the local fake upstream, marks it
sellable for plus/shared_5 using the same helpers the control's own test fixtures
use, and enrols it into commercial inventory. No real upstream credentials: the
session token is the literal string the fake upstream expects.

Refuses unless both origins are the *.lv2drill.invalid names.
"""
import json
import os
import sys

origin = os.environ["MIRROR_CONTROL_ORIGIN"]
mirror_origin = os.environ["MIRROR_PUBLIC_ORIGIN"]
ALLOWED = {"https://mirror.lv2drill.invalid", "https://control.lv2drill.invalid"}
if mirror_origin not in ALLOWED or origin not in ALLOWED:
    sys.exit("refused: drill only (origins must be the lv2drill.invalid names)")

from mirror_control import accounts, clock, commerce, environment  # noqa: E402
from mirror_control import slot_observability as snapshots  # noqa: E402
from mirror_control.db import Db  # noqa: E402
from mirror_control.identity import virtual_profile  # noqa: E402

path = environment.initialize(os.environ["MIRROR_CONTROL_STATE"], origin, mirror_origin)
db = Db(path)
db.migrate()
AID = "lv2drill-plus-1"
FAKE_COOKIE = "session-token-from-our-bundle"  # what tests/fake_upstream.py expects
at = clock.now()


def seed(c):
    if c.execute("SELECT 1 FROM accounts WHERE account_id=?", (AID,)).fetchone():
        return "exists"
    accounts.add_on(c, AID, tier="plus", purpose="paid", status="active", at=at)
    c.execute("UPDATE accounts SET client_profile=? WHERE account_id=?",
              (virtual_profile(AID, "UTC").as_json(), AID))
    accounts.put_credentials_on(c, AID, session_token=FAKE_COOKIE, at=at)
    # Egress = loopback proxy that only forwards to the local fake upstream.
    c.execute("INSERT OR IGNORE INTO egress(egress_id,url,state,created_at,exit_ip,timezone) "
              "VALUES ('lv2drill-egress',?,'active',?,'127.0.0.1','UTC')",
              (os.environ.get("DRILL_PROXY", "http://127.0.0.1:18984"), at))
    c.execute("UPDATE accounts SET slot_id='lv2drill-vm',egress_id='lv2drill-egress' WHERE account_id=?", (AID,))
    data = snapshots.normalize({"id": "lv2drill-vm", "status": "running", "schedulable": True, "timezone": "UTC"},
                               proxy={"exit_ip": "127.0.0.1", "timezone": "UTC"})
    snapshots.save_on(c, data, at, egress_id="lv2drill-egress", tiers=["plus"], chrome_ready=True)
    c.execute("UPDATE accounts SET slot_state='ready',client_egress_id=egress_id WHERE account_id=?", (AID,))
    commerce.set_policy_on(c, AID, "shared_5", at)
    commerce.enroll_on(c, AID, at)
    return "created"


def refresh(c):
    # The sellable check wants a fresh slot observation (< 15 min); re-save it.
    data = snapshots.normalize({"id": "lv2drill-vm", "status": "running", "schedulable": True, "timezone": "UTC"},
                               proxy={"exit_ip": "127.0.0.1", "timezone": "UTC"})
    snapshots.save_on(c, data, clock.now(), egress_id="lv2drill-egress", tiers=["plus"], chrome_ready=True)


result = db.write_now(seed)
db.write_now(refresh)
cap = db.read_now(lambda c: commerce.capacity_on(c, "lv2drill-site", "plus", "shared_5", at))
print(json.dumps({"seed": result, "account": AID, "capacity_plus_shared_5": cap}))
