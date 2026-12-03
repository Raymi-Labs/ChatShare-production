#!/usr/bin/env python3
"""M5 drill (public): mark the drill stack's running synthetic tasks finished through the
site's own internal API, exactly as the mirror would (POST /internal/tasks/finish).

The local fake upstream's stream never carries the turn-complete signal the mirror
waits for, so every journey leaves its task 'running', and a release drain (correctly)
waits for those. Runs inside the drill network namespace with the drill's synthetic key.

    docker run --rm --network container:lv2drill-public-holder --env-file KEYS -v STATE:/s:ro -v BIN:/drill:ro \
        --entrypoint python IMAGE -I /drill/pub_finish_tasks.py
"""
import http.client
import json
import os
import sqlite3

key = os.environ["MIRROR_CARPOOL_KEY"]
db = sqlite3.connect("file:/s/public.sqlite3?mode=ro", uri=True)
rows = db.execute("SELECT lease_id, task_id FROM pb_tasks WHERE state='running'").fetchall()
db.close()
done = 0
for lease_id, task_id in rows:
    c = http.client.HTTPConnection("127.0.0.1", 18971, timeout=10)
    c.request("POST", "/internal/tasks/finish", body=json.dumps({"lease_id": lease_id, "task_id": task_id,
                                                                  "state": "completed"}),
              headers={"content-type": "application/json", "x-carpool-key": key, "host": "site.lv2drill.invalid"})
    r = c.getresponse()
    done += r.status == 200 and json.loads(r.read()).get("changed") is True
    c.close()
print(json.dumps({"running_before": len(rows), "finished": done}))
