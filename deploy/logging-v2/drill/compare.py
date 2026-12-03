#!/usr/bin/env python3
"""M5 drill: compare two capture.py outputs (BEFORE vs AFTER rollback). Prints a verdict table as JSON lines.

Verdicts per item:
  identical        — byte-identical (inspect fields, probe body sha256, business table rows, file sha256)
  by_design        — differs for a documented reason (see REASONS); not a rollback defect
  volatile         — the probe already differed between its two BEFORE requests (time, nonce, request id)
  unexpected       — anything else: the rollback did not restore it
"""
import json
import sys

# Tables whose pre-existing rows the drill traffic during the v2 window may update, as
# (allowed columns, reason). Filled ONLY from columns observed in a drill and checked against
# the code; anything else is reported as unexpected.
WINDOW_UPDATES = {
    # Observed in the CONTROL run (plain restart of the same old images, no v2): the site
    # records the mirror's boot time and last-seen time (carpool/public_recovery.py:22,
    # public_benefit.py:419). Any (re)start rewrites them.
    "pb_execution_observer": (["boot_at", "seen_at"], "mirror boot/last-seen heartbeat; rewritten by any restart (seen in the control run)"),
    "pb_recovery_observer": (["boot_at", "seen_at"], "mirror boot/last-seen heartbeat; rewritten by any restart"),
    # Only when the drill sends seat requests between captures (journey runs): per-bucket
    # request counter of the public queue rate limit (carpool/public_queue.py:38 count=count+1).
    "pb_queue_rate": (["count"], "rate-limit counter incremented by each seat request made between captures"),
}
REASONS = {
    "audit.sqlite3": "v2 creates the append-only audit store beside the business DB; the old image never reads it",
    "audit.sqlite3-wal": "audit store WAL (v2 only)",
    "audit.sqlite3-shm": "audit store shared memory (v2 only)",
}


def load(p):
    return json.load(open(p))


def emit(**row):
    print(json.dumps(row, ensure_ascii=False))


def main():
    a, b = load(sys.argv[1]), load(sys.argv[2])
    counts = {"identical": 0, "by_design": 0, "volatile": 0, "unexpected": 0}

    def verdict(kind, item, v, **extra):
        counts[v] += 1
        if v != "identical":
            emit(kind=kind, item=item, verdict=v, **extra)

    for name, before in a["inspect"].items():
        after = b["inspect"].get(name)
        if not after:
            verdict("inspect", name, "unexpected", detail="missing after")
            continue
        nb, na = before["normalized"], after["normalized"]
        diffs = [k for k in sorted(set(nb) | set(na)) if k != "Config" and nb.get(k) != na.get(k)]
        diffs += ["Config." + k for k in sorted(set(nb["Config"]) | set(na["Config"]))
                  if nb["Config"].get(k) != na["Config"].get(k)]
        verdict("inspect", name, "unexpected" if diffs or not after["running"] else "identical",
                diffs=diffs, running=after["running"], revision_before=before["revision"],
                revision_after=after["revision"])
    pb = {p["probe"]: p for p in a["probes"]}
    for p in b["probes"]:
        q = pb.get(p["probe"])
        if q is None:
            verdict("probe", p["probe"], "unexpected", detail="not probed before")
            continue
        if q.get("sha1") != q.get("sha2") or q.get("status1") != q.get("status2"):
            verdict("probe", p["probe"], "volatile", status=[q.get("status1"), p.get("status1")])
            continue
        same = (q.get("status1"), q.get("sha1")) == (p.get("status1"), p.get("sha1")) == (p.get("status2"), p.get("sha2"))
        verdict("probe", p["probe"], "identical" if same else "unexpected",
                status=[q.get("status1"), p.get("status1")], bytes=[q.get("bytes1"), p.get("bytes1")],
                request_id_header=[q.get("rid1"), p.get("rid1")])
    for db in sorted(set(a["sqlite"]) | set(b["sqlite"])):
        base = db.rsplit("/", 1)[-1]
        if db not in a["sqlite"]:
            verdict("sqlite", db, "by_design" if base in REASONS else "unexpected", reason=REASONS.get(base, "new DB"),
                    tables={t: v["rows"] for t, v in b["sqlite"][db]["tables"].items()})
            continue
        if db not in b["sqlite"]:
            verdict("sqlite", db, "unexpected", detail="DB vanished")
            continue
        x, y = a["sqlite"][db], b["sqlite"][db]
        verdict("sqlite-schema", db, "identical" if x["schema_sha"] == y["schema_sha"] else "unexpected")
        for t in sorted(set(x["tables"]) | set(y["tables"])):
            tx, ty = x["tables"].get(t), y["tables"].get(t)
            if not tx or not ty:
                verdict("table", f"{base}:{t}", "unexpected", detail="table added/removed")
            elif tx["class"] == "log":
                verdict("table", f"{base}:{t}", "identical" if tx["rows"] == ty["rows"] else "by_design",
                        reason="log/telemetry table: rows grow with every request (not a business fact)",
                        rows=[tx["rows"], ty["rows"]])
            elif tx["sha"] == ty["sha"]:
                verdict("table", f"{base}:{t}", "identical", rows=[tx["rows"], ty["rows"]])
            else:
                rx, ry = tx.get("row_sha", {}), ty.get("row_sha", {})
                changed = sorted(k for k in rx if k in ry and rx[k] != ry[k])
                removed = sorted(k for k in rx if k not in ry)
                added = sorted(k for k in ry if k not in rx)
                if removed or changed:
                    cols = sorted({c for k in changed for c in rx[k] if rx[k][c] != ry[k].get(c)})
                    allowed = WINDOW_UPDATES.get(t)
                    ok = bool(allowed) and not removed and set(cols) <= set(allowed[0])
                    verdict("table", f"{base}:{t}", "by_design" if ok else "unexpected",
                            reason=allowed[1] if ok else "rows that existed BEFORE were changed or removed",
                            rows=[tx["rows"], ty["rows"]], changed=len(changed), changed_columns=cols,
                            removed=len(removed), added=len(added))
                else:
                    verdict("table", f"{base}:{t}", "by_design", rows=[tx["rows"], ty["rows"]], added=len(added),
                            reason="only NEW rows, written by traffic between the two captures (incl. the capture probes and any v2-window journey); "
                                   "every row that existed BEFORE is byte-identical. Rollback does not revert data "
                                   "(no migrations; the old image reads these rows)")
    for root in sorted(set(a["files"]) | set(b["files"])):
        fa, fb = a["files"].get(root, {}), b["files"].get(root, {})
        for rel in sorted(set(fa) | set(fb)):
            base = rel.rsplit("/", 1)[-1]
            x, y = fa.get(rel), fb.get(rel)
            if x and y and x["sha"] == y["sha"] and x["mode"] == y["mode"]:
                verdict("file", f"{root.rsplit('/', 1)[-1]}/{rel}", "identical")
            elif not x and base in REASONS:
                verdict("file", f"{root.rsplit('/', 1)[-1]}/{rel}", "by_design", reason=REASONS[base])
            elif rel.startswith(("ledger/", "usage/")) and x and y:
                verdict("file", f"{root.rsplit('/', 1)[-1]}/{rel}", "by_design",
                        reason="mirror per-account conversation ledger / usage counters: updated by chats made "
                               "between captures (written by v2 AND old image alike)", size=[x["size"], y["size"]])
            elif base.startswith("telemetry.") or ".telemetry" in base:
                verdict("file", f"{root.rsplit('/', 1)[-1]}/{rel}", "by_design",
                        reason="telemetry buffer/log store: grows with every request and restart (not business data)",
                        size=[x and x["size"], y and y["size"]])
            elif base.endswith((".sqlite3", ".sqlite3-wal", ".sqlite3-shm", ".db")) or ".sqlite3." in base:
                verdict("file", f"{root.rsplit('/', 1)[-1]}/{rel}", "by_design",
                        reason="SQLite file bytes change on checkpoint/page reuse; data compared logically above",
                        size=[x and x["size"], y and y["size"]])
            else:
                verdict("file", f"{root.rsplit('/', 1)[-1]}/{rel}", "unexpected",
                        before=bool(x), after=bool(y))
    emit(summary=counts)
    sys.exit(1 if counts["unexpected"] else 0)


if __name__ == "__main__":
    main()
