"""Host-only orchestration. No VM lifecycle, proxy rewrites or credential logs."""

import asyncio
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import urllib.error
import urllib.parse
import urllib.request
from . import audit, clock, chrome_imports as imports, chrome_transport, linux_chrome
from . import slot_observability as snapshots, slot_egress
from .job_deadline import deadline
from .private_endpoint import allowed


class PanelError(ValueError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def panel(config, path):
    cfg = config.get("vm2api", {})
    base = cfg.get("base_url", "")
    if not allowed(base, cfg.get("bridge_host", "")):
        raise PanelError("panel_config_invalid")
    # Only known read endpoints. Panel VM probe rotates Codex credentials and
    # enriched detail can change scheduling; neither belongs in this worker.
    if path not in (
        "/api/panel/vms/fleet-status",
        "/api/panel/proxies",
        "/admin/quota",
    ) and not re.fullmatch(r"/admin/vms/[A-Za-z0-9_.-]+", path):
        raise PanelError("panel_endpoint_forbidden")
    token = (
        cfg.get("admin_key") if path.startswith("/admin/") else cfg.get("panel_token")
    )
    if not token:
        raise PanelError("panel_auth_missing")
    request = urllib.request.Request(
        base.rstrip("/") + path, headers={"Authorization": "Bearer " + token}
    )
    try:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )
        with opener.open(request, timeout=20) as answer:
            raw = answer.read(2_000_001)
            if len(raw) > 2_000_000:
                raise PanelError("panel_response_too_large")
            data = json.loads(raw)
        if not isinstance(data, dict) or data.get("ok") is False:
            raise PanelError("panel_response_invalid")
        return data.get("data", data)
    except urllib.error.HTTPError as error:
        raise PanelError("panel_http_" + str(error.code)) from None
    except (urllib.error.URLError, ValueError, OSError):
        raise PanelError("panel_read_failed") from None


def pool_members(config, sid, detail, runtime):
    """Read only pool IDs from host metadata; never return raw configuration.

    vm2api's read-only VM/quota API omits the account-pool membership file.
    Explicit shared_vm mode uses the parent VM policy for in-VM members;
    otherwise members are separate VM records. Never infer this from a 404.
    """
    root = config.get("vm2api", {}).get("pool_config_root")
    path = (
        Path(root) / snapshots.identifier(sid) / "account-pool.json" if root else None
    )
    if path is not None and path.exists():
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 262144:
            raise PanelError("pool_metadata_invalid")
        ids = json.loads(path.read_text(encoding="utf-8"))["accounts"]
        if not isinstance(ids, list) or len(ids) > 100 or len(set(ids)) != len(ids):
            raise PanelError("pool_metadata_invalid")
        policy_scope = config.get('vm2api', {}).get('pool_member_policy', 'member')
        if policy_scope not in ('member', 'shared_vm'):
            raise PanelError('pool_metadata_invalid')
        members = []
        for member_id in ids:
            member_id = snapshots.identifier(member_id)
            member = detail(sid if policy_scope == 'shared_vm' else member_id)
            members.append(
                {
                    "id": member_id,
                    "concurrency": member["max_concurrency"],
                    "weight": member["weight"],
                }
            )
        return members, {sid} if policy_scope == 'shared_vm' else {sid, *ids}
    return [
        {
            "id": r["account_id"],
            "concurrency": r["max_concurrency"],
            "weight": detail(sid)["weight"],
        }
        for r in runtime
        if r.get("vm_id") == sid
    ], {sid}


def sync(db, config, slot_id="all", *, read_panel=panel, job=None, generation=None):
    if config.get("managed_only") is True:
        selected = set(config.get("slot_routes") or {})
        if not selected or (slot_id != "all" and slot_id not in selected):
            raise PanelError("managed_slot_not_configured")
        if slot_id != "all":
            selected = {slot_id}
        from .public_slot_worker import sync_owned
        if generation is None:
            generation = db.write_now(lambda c: snapshots.begin_on(c, slot_id, job))
        sync_owned(db, config, selected=selected, job=job, generation=generation)
        return
    now = clock.now()
    if generation is None:
        generation = db.write_now(lambda c: snapshots.begin_on(c, slot_id, job))
    owned = db.read_now(lambda c: {r[0] for r in c.execute("SELECT slot_id FROM public_slots WHERE source='managed'")})
    from .public_slot_worker import sync_owned
    sync_owned(db, config)
    source = read_panel
    def read_panel(config, path):
        db.read_now(lambda c: snapshots.guard_on(c, job, slot_id, generation))
        result = source(config, path)
        db.read_now(lambda c: snapshots.guard_on(c, job, slot_id, generation))
        return result
    try:
        fleet = read_panel(config, "/api/panel/vms/fleet-status")["items"]
        proxies = read_panel(config, "/api/panel/proxies").get("proxies", [])
        runtime = read_panel(config, "/admin/quota").get("accounts", [])
        proxy_by_id = {p["id"]: p for p in proxies}
        details = {}

        def detail(sid):
            if sid not in details:
                details[sid] = read_panel(
                    config, "/admin/vms/" + snapshots.identifier(sid)
                )["vm"]
            return details[sid]

        slots_to_sync = [
            item for item in fleet if item["id"] not in owned and (slot_id == "all" or item["id"] == slot_id)
            and (not config.get("slot_routes") or item["id"] in config["slot_routes"])
        ]
        if not slots_to_sync:
            if owned: return
            raise PanelError("slot_missing")
        failed = False
        if slot_id == "all":
            for missing in set(config.get("slot_routes", {})) - owned - {i["id"] for i in slots_to_sync}:
                db.write_now(lambda c: snapshots.fail_on(c, missing, "slot_missing", now, job=job, generation=generation))
                failed = True
        for item in slots_to_sync:
            sid = snapshots.identifier(item["id"])
            try:
                raw = detail(sid)
                proxy = proxy_by_id.get(raw.get("proxy_id"), raw.get("proxy") or {})
                geo = proxy.get("geo") or {}
                proxy = {
                    **proxy,
                    "exit_ip": geo.get("ip")
                    or geo.get("exit_ip")
                    or proxy.get("exit_ip", ""),
                    "timezone": geo.get("timezone") or proxy.get("timezone", ""),
                }
                members, runtime_ids = pool_members(config, sid, detail, runtime)
                vm = {
                    **raw,
                    "runtime_type": item.get("runtime_kind", ""),
                    "policy": {
                        "maxConcurrency": raw.get("max_concurrency", 0),
                        "weight": raw.get("weight", 1),
                    },
                    "inflight": sum(
                        int(r.get("inflight", 0))
                        for r in runtime
                        if r.get("vm_id") in runtime_ids
                    ),
                }
                data = snapshots.normalize(vm, proxy=proxy, members=members)
                route_cfg = (config.get("slot_routes") or {}).get(sid, {})
                relay = route_cfg.get("relay_socks", "")
                # Prepare and persist egress plus snapshot in the same fenced transaction.
                # Proxy credentials belong only in egress.url, never snapshot/audit fields.
                chrome = {}
                try:
                    chrome = chrome_transport.route(sid, config.get("chrome_config"))
                    chrome["runtime_ready"] = chrome_transport.runtime_ready(chrome)
                except (ValueError, OSError, KeyError):
                    pass
                def save(c):
                    snapshots.guard_on(c, job, sid, generation)
                    eid, ip, timezone = slot_egress.save_on(c, sid, proxy, data, now, relay=relay)
                    observed = c.execute("SELECT last_error FROM slot_snapshots WHERE slot_id=?", (sid,)).fetchone()
                    drift = bool(observed and observed[0] == "egress_drift")
                    ready = bool(chrome.get("runtime_ready")) and chrome.get("timezone") == data["proxy_timezone"] and chrome.get("proxy_id") == data["proxy_id"]
                    snapshots.save_on(c, data, now, egress_id=eid,
                        tiers=route_cfg.get("tiers", []), chrome_ready=ready, egress_drift=drift, job=job, generation=generation)
                db.write_now(save)
            except Exception as error:
                if str(error) in ("job_expired", "observation_superseded"):
                    raise
                failure_code = str(error) if isinstance(error, PanelError) else "slot_metadata_invalid"
                db.write_now(
                    lambda c: snapshots.fail_on(c, sid, failure_code, now, job=job, generation=generation)
                )
                failed = True
        if failed:
            raise PanelError("slot_metadata_invalid")
    except Exception as error:
        if str(error) in ("job_expired", "observation_superseded"):
            raise
        code = str(error) if isinstance(error, PanelError) else "panel_sync_failed"

        def fail(c):
            ids = (
                sorted(set(config.get("slot_routes", {})) | {r[0] for r in c.execute("SELECT slot_id FROM slot_snapshots")})
                if slot_id == "all"
                else [slot_id]
            )
            for sid in ids:
                if sid in owned:continue
                snapshots.fail_on(c, sid, code, now, job=job, generation=generation)

        if code != "slot_metadata_invalid":
            db.write_now(fail)
        raise PanelError(code) from None


def probe_egress(proxy):
    """Stateless read through the existing relay; never call panel probeById,
    which may disable the proxy or restore VM scheduling on success."""
    from curl_cffi import requests

    try:
        response = requests.get(
            "https://ipinfo.io/json", proxy=proxy, timeout=20, allow_redirects=False
        )
        if response.status_code != 200:
            raise ValueError("probe_failed")
        data = response.json()
        timezone = snapshots.zone(data["timezone"])
        if not timezone:
            raise ValueError('timezone_missing')
        return {"exit_ip": str(ipaddress.ip_address(data["ip"])), "timezone": timezone}
    except Exception:
        raise ValueError("egress_probe_failed") from None


def probe(db, config, slot_id, *, job=None):
    if config.get('managed_only') is True:
        return sync(db, config, slot_id, job=job)
    generation = db.write_now(lambda c: snapshots.begin_on(c, slot_id, job))
    record = db.read_now(lambda c: c.execute("SELECT e.url FROM slot_snapshots s JOIN egress e ON e.egress_id=s.egress_id WHERE s.slot_id=?", (slot_id,)).fetchone())
    relay = record[0] if record else ""
    if not relay.startswith("socks5h://"):
        raise ValueError("slot_egress_missing")
    try:
        found = probe_egress(relay)
    except Exception:
        db.write_now(lambda c: snapshots.fail_on(c, slot_id, "egress_probe_failed", clock.now(),
                                                job=job, generation=generation))
        raise

    def work(c):
        snapshots.guard_on(c, job, slot_id, generation)
        row = c.execute("SELECT * FROM egress WHERE url=?", (relay,)).fetchone()
        if not row:
            raise ValueError("slot_egress_missing")
        if (row["exit_ip"] and row["exit_ip"] != found["exit_ip"]) or (
            row["timezone"] and row["timezone"] != found["timezone"]
        ):
            raise ValueError("egress_drift")
        c.execute(
            "UPDATE egress SET exit_ip=?,timezone=?,probed_at=? WHERE egress_id=?",
            (found["exit_ip"], found["timezone"], clock.now(), row["egress_id"]),
        )

    db.write_now(work)
    sync(db, config, slot_id, job=job, generation=generation)


async def chrome_job(db, config, job, ref):
    if job["kind"] in ("chrome.st", "chrome.staged"):
        from .public_st_import import execute
        async with asyncio.timeout(max(1, job["lease_until"] - clock.now())):
            return await execute(db, config, job, ref)
    remaining = job["lease_until"] - clock.now()
    if remaining <= 0:
        raise ValueError("job_expired")
    try:
        async with asyncio.timeout(remaining):
            await _chrome_job(db, config, job, ref)
    except TimeoutError:
        raise ValueError("job_expired") from None


async def _chrome_job(db, config, job, ref):
    def current():
        db.read_now(lambda c: snapshots.guard_on(c, job))
    current()
    async def request(*args, **kwargs):
        current()
        result = await chrome_transport.request(*args, **kwargs)
        current()
        return result
    row = db.read_now(
        lambda c: c.execute(
            "SELECT * FROM chrome_imports WHERE id=?", (ref,)
        ).fetchone()
    )
    if not row:
        raise ValueError("import_unavailable")
    row = dict(row)
    route = chrome_transport.route(row["slot_id"], config.get("chrome_config"))
    action = job["kind"].split(".")[1]
    if action == "close":
        disposable = db.read_now(lambda c: c.execute(
            "SELECT 1 FROM public_st_requests WHERE import_id=? AND NOT EXISTS "
            "(SELECT 1 FROM accounts WHERE slot_id=? AND slot_webchat_id=?)",
            (ref, row['slot_id'], row['profile_id'])).fetchone())
        if disposable and row['state'] in ('failed','expired','cancelled'):
            await request(route, 'POST', '/profiles/'+row['profile_id']+'/discard', {})
            def forget(c):
                snapshots.guard_on(c, job)
                c.execute('DELETE FROM public_chrome_profiles WHERE slot_id=? AND profile_id=?', (row['slot_id'],row['profile_id']))
                snap=c.execute('SELECT pool_members FROM slot_snapshots WHERE slot_id=?',(row['slot_id'],)).fetchone()
                if snap:
                    c.execute('UPDATE slot_snapshots SET pool_members=? WHERE slot_id=?',
                        (json.dumps([m for m in json.loads(snap[0]) if m['id']!=row['profile_id']]),row['slot_id']))
            db.write_now(forget)
        if row["chrome_session"]:
            await request(
                route, "POST", "/sessions/" + row["chrome_session"] + "/close", {}
            )
        return
    if action == "open" and row["state"] == "browser" and row["chrome_session"]:
        return  # Resume after committing the session but before finishing its job.
    if action in ("capture", "validate") and row["state"] == "verified":
        return
    if row["expires_at"] <= clock.now() or row["state"] not in (
        "opening",
        "validating",
    ):
        raise ValueError("import_expired")
    slot = db.read_now(
        lambda c: imports.require_slot_on(c, row["slot_id"], row["tier"], clock.now())
    )
    if (
        slot["revision"] != row["slot_revision"]
        or route["timezone"] != slot["proxy_timezone"]
    ):
        raise ValueError("slot_changed")
    db.read_now(lambda c: imports.require_preview_on(c, row))
    if action == "open":
        current()
        result = await chrome_transport.request(
            route,
            "POST",
            "/sessions",
            {
                "profile_id": row["profile_id"],
                "slot_id": row["slot_id"],
                "timezone": slot["proxy_timezone"],
                "expires_at": row["expires_at"],
                "request_id": ref,
                "proxy_id": slot["proxy_id"],
                "proxy_url": db.read_now(lambda c: c.execute("SELECT url FROM egress WHERE egress_id=?", (slot["egress_id"],)).fetchone()[0]),
            },
        )
        session = result.get("session_id", "")
        if not re.fullmatch(r"[a-f0-9]{32}", session):
            raise ValueError("chrome_response_invalid")

        def opened(c):
            if not snapshots.current_on(c, job, clock.now()):
                raise ValueError("job_expired")
            if (
                c.execute(
                    "UPDATE chrome_imports SET state='browser',chrome_session=? WHERE id=? AND state='opening' AND expires_at>?",
                    (session, ref, clock.now()),
                ).rowcount
                != 1
            ):
                raise ValueError("import_expired")
            imports.require_preview_on(c, row)
            snapshots.finish_on(c, job, clock.now())

        try:
            db.write_now(opened)
        except Exception:
            await chrome_transport.request(
                route, "POST", "/sessions/" + session + "/close", {}
            )
            raise
        return
    bundle = (
        (
            await request(
                route, "POST", "/sessions/" + row["chrome_session"] + "/capture", {}
            )
        )
        if action == "capture"
        else json.loads(row["bundle_json"])
    )
    if action == "validate" and "session_token" in bundle:
        captured = await request(route, "POST", "/sessions/" + row["chrome_session"] + "/capture", {})
        bundle = linux_chrome.replace_session(captured, bundle["session_token"])
    if bundle.get("exit_ip") != slot["exit_ip"]:
        raise ValueError("exit_ip_mismatch")
    profile, jar = linux_chrome.capture_profile(
        linux_chrome.manual_bundle(bundle), slot["proxy_timezone"]
    )
    egress = db.read_now(
        lambda c: c.execute(
            "SELECT url FROM egress WHERE egress_id=?", (slot["egress_id"],)
        ).fetchone()
    )[0]
    from mirror.import_validation import validate

    current()
    expected_email = db.read_now(lambda c: c.execute("SELECT upstream_email FROM accounts WHERE account_id=?", (row["account_id"],)).fetchone())
    options = {"expected_email": expected_email[0]} if expected_email and expected_email[0] else {}
    proof = await validate(
        bundle, profile, jar, egress, row["account_id"], row["tier"], slot["exit_ip"], **options
    )
    current()
    proof.update(validated_at=clock.now(), chrome_base=route["base_url"])
    summary = {
        **proof["identity"],
        "user_agent": profile["user_agent"],
        "platform": profile["platform"],
        "timezone": profile["timezone"],
        "device": hashlib.sha256(profile["device_id"].encode()).hexdigest()[:12],
        "exit_ip": proof["exit_ip"],
    }

    def verified(c):
        if not snapshots.current_on(c, job, clock.now()):
            raise ValueError("job_expired")
        if (
            c.execute(
                "UPDATE chrome_imports SET state='verified',bundle_json='',verified_json=?,summary_json=? "
                "WHERE id=? AND state='validating' AND expires_at>?",
                (json.dumps(proof), json.dumps(summary), ref, clock.now()),
            ).rowcount
            != 1
        ):
            raise ValueError("import_expired")
        imports.require_preview_on(c, row)
        snapshots.finish_on(c, job, clock.now())
        audit.record_on(
            c,
            row["admin_id"],
            "import.verified",
            ref,
            "Linux Chrome slot=" + row["slot_id"],
            clock.now(),
        )

    db.write_now(verified)


def execute(db, config, job):
    ref = json.loads(job["payload_json"])["ref"]
    error = ""
    actual = {}
    try:
        with deadline(job["lease_until"]):
            if job["kind"] == "slot.manage":
                from .public_slot_worker import execute as manage
                manage(db, config, job, ref)
            elif job["kind"] == "slot.sync":
                sync(db, config, ref, job=job)
            elif job["kind"] == "slot.probe":
                probe(db, config, ref, job=job)
            elif job["kind"] == "chrome.keepalive":
                from worker import _run_keepalive, Db as WorkerDb
                _run_keepalive(db, config, job)
                return
            else:
                asyncio.run(chrome_job(db, config, job, ref))
    except Exception as exc:
        # Even exceptions raised by untrusted service responses cannot enter logs.
        allowed = {
            "controller_not_configured", "controller_failed", "runtime_not_ready", "slot_operation_failed", "exclusive_in_use",
            "proxy_route_mismatch", "timezone_route_mismatch",
            "import_open_failed", "import_inject_failed", "import_persist_failed",
            "import_reopen_failed", "import_capture_failed",
            "slot_unavailable",
            "slot_egress_missing",
            "slot_egress_drift",
            "slot_changed",
            "account_exists",
            "account_mismatch",
            "email_mismatch",
            "account_changed", "repair_binding_changed", "account_busy",
            "move_slot_not_ready", "move_slot_full", "move_session_unavailable",
            "managed_slot_not_configured", "managed_slot_missing", "managed_slot_uses_legacy_relay",
            "profile_owned",
            "profile_busy",
            "observation_superseded",
            "profile_missing",
            "profile_invalid",
            "linux_chrome_required",
            "chrome_version_unsupported",
            "timezone_mismatch",
            "device_mismatch",
            "guest_or_free",
            "guest_or_identity_missing",
            "plan_mismatch",
            "session_dead",
            "exit_ip_mismatch",
            "import_expired",
            "job_expired",
            "chrome_service_timeout",
            "chrome_service_unreachable",
            "chrome_config_invalid",
            "chrome_runtime_failed",
            "chrome_service_http_409",
            "slot_metadata_invalid",
            "egress_probe_failed",
            "egress_drift",
            "chrome_route_missing",
            "chrome_route_invalid",
            "chrome_not_configured",
            "panel_sync_failed",
            "panel_read_failed",
        }
        error = str(exc) if str(exc) in allowed else "operation_failed"
        # This identity is visible only in its owning admin preview; never job/audit logs.
        observed = getattr(exc, "actual", {})
        if isinstance(observed, dict):
            actual = {k: str(observed[k])[:254] for k in ("account_id", "email", "plan") if k in observed}

    def finish(c):
        if not snapshots.current_on(c, job, clock.now()):
            return
        if (
            error
            and job["kind"].startswith("chrome.")
            and job["kind"] != "chrome.close"
        ):
            c.execute(
                "UPDATE chrome_imports SET state='failed',error=?,summary_json=?,bundle_json='',verified_json='',vnc_token_hash='',vnc_connected=0 "
                "WHERE id=? AND state NOT IN ('committed','cancelled','expired')",
                (error, json.dumps(actual), ref),
            )
        if error and job['kind'] in ('chrome.st', 'chrome.staged'):
            snapshots.enqueue_on(c, 'chrome.close', ref, job['created_by'], clock.now())
        snapshots.finish_on(c, job, clock.now(), error)

    db.write_now(finish)


def schedule_on(conn, at):
    snapshots.recover_on(conn, at)
    imports.expire_on(conn, at)
    last = (
        conn.execute(
            "SELECT MAX(created_at) FROM jobs WHERE kind='slot.sync' AND json_extract(payload_json,'$.ref')='all'"
        ).fetchone()[0]
        or 0
    )
    if at - last >= snapshots.INTERVAL:
        snapshots.enqueue_on(conn, "slot.sync", "all", "slot-worker", at)
    for row in conn.execute(
        "SELECT id FROM chrome_imports WHERE state='expired' AND (chrome_session<>'' OR "
        "EXISTS (SELECT 1 FROM public_st_requests WHERE import_id=chrome_imports.id))"
    ):
        # A completed close is idempotent; service also enforces expiry locally.
        if not conn.execute(
            "SELECT 1 FROM jobs WHERE kind='chrome.close' AND payload_json=?",
            (json.dumps({"ref": row["id"]}, sort_keys=True),),
        ).fetchone():
            snapshots.enqueue_on(conn, "chrome.close", row["id"], "slot-worker", at)
