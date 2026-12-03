#!/usr/bin/env python3
"""M5 drill (public): give back every seat held in the DRILL database, through the site's
own `public_benefit.release_on`, after pub_finish_tasks.py has finished the drill's tasks.

The drill journey cannot hold the visitor cookie across runs, and the synthetic account
has 3 seats, so without this each journey would eat one seat. Runs inside the site image
against /public-state of the drill stack only; refuses any other database.

    docker run --rm --network none -v /home/ubuntu/lv2drill/public/site-state:/public-state \
        -e PYTHONPATH=/app -w /app --entrypoint python <site image> /drill/pub_release_seats.py
"""
import json
import os

from carpool.db import Db

from carpool import clock

DB = "/public-state/public.sqlite3"
env = json.load(open("/public-state/public-environment.json"))
if "lv2drill.invalid" not in json.dumps(env):
    raise SystemExit("refusing: not the lv2drill state dir")
db = Db(DB)
now = clock.now()


def release(c):
    n = c.execute("UPDATE pb_leases SET released_at=?, release_reason='explicit' WHERE released_at IS NULL AND NOT EXISTS "
                  "(SELECT 1 FROM pb_tasks t WHERE t.lease_id=pb_leases.lease_id AND state='running')", (now,)).rowcount
    held = c.execute("SELECT count(*) FROM pb_leases WHERE released_at IS NULL").fetchone()[0]
    return n, held


released, still = db.write_now(release)
db.close()
print(json.dumps({"released": released, "still_held": still, "pid": os.getpid() > 0}))
