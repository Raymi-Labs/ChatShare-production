"""Synthetic boundary tests; no real panel, proxy, browser account or credentials."""

import json
import pytest
from carpool import slot_observability as snapshots
from carpool import chrome_imports as imports
from tests.conftest import add_account
from tests import test_console_v2

client = test_console_v2.client  # Reuse the authenticated console fixture.


def seed_slot(db, at, slot="vm-plus-pool-1"):
    data = snapshots.normalize(
        {
            "id": slot,
            "name": "Plus VM",
            "status": "running",
            "schedulable": True,
            "timezone": "America/New_York",
            "timezone_source": "proxy_geo",
            "platform": "Linux",
            "policy": {"maxConcurrency": 4, "weight": 2},
        },
        proxy={
            "id": "azure",
            "host": "proxy.test",
            "port": 1080,
            "scheme": "socks5",
            "exit_ip": "192.0.2.8",
            "timezone": "America/New_York",
            "password": "NEVER_RENDER_PROXY_SECRET",
            "username": "NEVER_RENDER_USER",
        },
        members=[
            {
                "id": "plus-01",
                "concurrency": 1,
                "weight": 2,
                "email": "NEVER_RENDER_EMAIL",
            }
        ],
    )

    def work(c):
        c.execute(
            "INSERT OR IGNORE INTO egress(egress_id,url,state,created_at,timezone,exit_ip) VALUES ('g-slot','socks5h://relay.test:1080','active',?,'America/New_York','192.0.2.8')",
            (at,),
        )
        snapshots.save_on(
            c, data, at, egress_id="g-slot", tiers=["plus", "free"], chrome_ready=True
        )

    db.write_now(work)
    return slot


def test_snapshot_allowlist_stale_and_failed_sync(db, at):
    slot = seed_slot(db, at)
    row = db.read_now(lambda c: snapshots.get_on(c, slot, at + 899))
    assert row["available"] and not row["stale"] and row["available_capacity"] == 4
    assert "NEVER_RENDER" not in json.dumps(row)
    db.write_now(lambda c: snapshots.fail_on(c, slot, "panel_http_503", at + 900))
    row = db.read_now(lambda c: snapshots.get_on(c, slot, at + 900))
    assert row["stale"] and not row["available"] and row["last_synced_at"] == at
    assert row["last_error"] == "panel_http_503"


def test_host_jobs_fence_and_deduplicate(db, at):
    slot = seed_slot(db, at)
    key = db.write_now(
        lambda c: snapshots.enqueue_on(c, "slot.probe", slot, "admin", at)
    )
    assert key == db.write_now(
        lambda c: snapshots.enqueue_on(c, "slot.probe", slot, "admin", at)
    )
    first = db.write_now(lambda c: snapshots.claim_on(c, at))
    second = db.write_now(lambda c: snapshots.claim_on(c, at + 301))
    with pytest.raises(ValueError):
        db.write_now(lambda c: snapshots.finish_on(c, first, at + 302))
    db.write_now(lambda c: snapshots.finish_on(c, second, at + 302))


def test_mapping_confirmation_and_profile_lock(db, at):
    slot = seed_slot(db, at)
    aid = "ce0373ce-0000-0000-0000-000000000001"
    add_account(db, aid)
    db.write_now(
        lambda c: c.execute(
            "UPDATE accounts SET slot_id='',egress_id=NULL WHERE account_id=?", (aid,)
        )
    )
    assert imports.suggest(aid) == (slot, "plus-01")
    with pytest.raises(ValueError):
        db.write_now(
            lambda c: imports.create_on(c, "admin", "sid", aid, "plus", slot, False, at)
        )
    draft = db.write_now(
        lambda c: imports.create_on(c, "admin", "sid", aid, "plus", slot, True, at)
    )
    with pytest.raises(ValueError):
        db.write_now(
            lambda c: imports.create_on(c, "other", "sid", aid, "plus", slot, True, at)
        )
    assert (
        db.read_now(
            lambda c: c.execute(
                "SELECT slot_id FROM accounts WHERE account_id=?", (aid,)
            ).fetchone()[0]
        )
        == ""
    )
    assert draft["profile_id"] == "plus-01"


def test_vnc_admin_session_expiry_replay(db, at):
    slot = seed_slot(db, at)
    d = db.write_now(
        lambda c: imports.create_on(c, "admin", "sid", "", "plus", slot, True, at)
    )
    db.write_now(
        lambda c: c.execute(
            "UPDATE chrome_imports SET state='browser',chrome_session='private' WHERE id=?",
            (d["id"],),
        )
    )
    token = db.write_now(lambda c: imports.issue_vnc_on(c, d["id"], "admin", "sid", at))
    with pytest.raises(ValueError):
        db.write_now(
            lambda c: imports.consume_vnc_on(c, d["id"], "other", "sid", token, at)
        )
    with pytest.raises(ValueError):
        db.write_now(
            lambda c: imports.consume_vnc_on(c, d["id"], "admin", "other", token, at)
        )
    db.write_now(
        lambda c: imports.consume_vnc_on(c, d["id"], "admin", "sid", token, at + 1)
    )
    with pytest.raises(ValueError):
        db.write_now(
            lambda c: imports.consume_vnc_on(c, d["id"], "admin", "sid", token, at + 2)
        )
    db.write_now(
        lambda c: c.execute(
            "UPDATE chrome_imports SET vnc_connected=0 WHERE id=?", (d["id"],)
        )
    )
    token = db.write_now(
        lambda c: imports.issue_vnc_on(c, d["id"], "admin", "sid", at + 3)
    )
    with pytest.raises(ValueError):
        db.write_now(
            lambda c: imports.consume_vnc_on(c, d["id"], "admin", "sid", token, at + 64)
        )


def bundle():
    return {
        "schema_version": 2,
        "exit_ip": "192.0.2.8",
        "cookies": [
            {
                "name": "__Secure-next-auth.session-token",
                "value": "synthetic-only",
                "domain": ".chatgpt.com",
                "path": "/",
                "expires": -1,
            },
            {
                "name": "oai-did",
                "value": "device-fixture",
                "domain": ".chatgpt.com",
                "path": "/",
                "expires": -1,
            },
        ],
        "client_profile": {
            "user_agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/150.0.0.0 Safari/537.36",
            "fingerprint": "chrome150",
            "platform": "Linux x86_64",
            "locale": "zh-CN",
            "timezone": "America/New_York",
            "screen_width": 1440,
            "screen_height": 1000,
            "viewport_width": 1400,
            "viewport_height": 900,
            "hardware_concurrency": 4,
            "pixel_ratio": 1.0,
            "device_id": "device-fixture",
            "dark_mode": False,
            "app_name": "chatgpt.com",
        },
    }


def verified(db, draft, at, account="account-new"):
    from carpool.linux_chrome import capture_profile

    profile, jar = capture_profile(bundle(), "America/New_York")
    jar["__Secure-next-auth.session-token"] = "refreshed-synthetic"
    proof = {
        "profile": profile,
        "jar": jar,
        "identity": {
            "account_id": account,
            "email": "example@example.test",
            "plan": "plus",
        },
        "validated_at": at,
        "chrome_base": "https://chrome.internal",
    }
    db.write_now(
        lambda c: c.execute(
            "UPDATE chrome_imports SET state='verified',verified_json=?,summary_json=? WHERE id=?",
            (json.dumps(proof), json.dumps(proof["identity"]), draft["id"]),
        )
    )


def test_commit_new_preview_no_partial_account_and_restart(db, at):
    from carpool import accounts
    from carpool.db import Db

    slot = seed_slot(db, at)
    d = db.write_now(
        lambda c: imports.create_on(c, "admin", "sid", "", "plus", slot, True, at)
    )
    assert not db.read_now(lambda c: c.execute("SELECT 1 FROM accounts").fetchone())
    verified(db, d, at)
    assert "refreshed-synthetic" not in json.dumps(
        db.read_now(
            lambda c: imports.public(imports.get_on(c, d["id"], "admin", "sid", at))
        )
    )
    with pytest.raises(ValueError):
        db.write_now(lambda c: imports.commit_on(c, d["id"], "admin", "sid", False, at))
    aid = db.write_now(
        lambda c: imports.commit_on(c, d["id"], "admin", "sid", True, at)
    )
    old = db.read_now(lambda c: accounts.credentials_for_on(c, aid))
    assert old["jar"]["__Secure-next-auth.session-token"] == "refreshed-synthetic"
    assert (
        old["client"]["device_id"] == "device-fixture"
        and old["fingerprint"] == "chrome150"
    )
    assert old["proxy"] == "socks5h://relay.test:1080" and old["binding_version"] == 1
    restored = Db(db.path)
    try:
        assert restored.read_now(lambda c: accounts.credentials_for_on(c, aid)) == old
    finally:
        restored.close()
    assert (
        db.read_now(
            lambda c: c.execute("SELECT verified_json FROM chrome_imports").fetchone()[
                0
            ]
        )
        == ""
    )
    with pytest.raises(ValueError):
        db.write_now(lambda c: imports.commit_on(c, d["id"], "admin", "sid", True, at))


def test_existing_mapping_commit_replaces_virtual_profile_and_fences_versions(db, at):
    slot = seed_slot(db, at)
    aid = "ce0373ce-fixture"
    add_account(db, aid)
    db.write_now(
        lambda c: c.execute(
            "UPDATE accounts SET slot_id='',egress_id=NULL WHERE account_id=?", (aid,)
        )
    )
    d = db.write_now(
        lambda c: imports.create_on(c, "admin", "sid", aid, "plus", slot, True, at)
    )
    verified(db, d, at, aid)
    from carpool import accounts

    db.write_now(
        lambda c: accounts.put_credentials_on(c, aid, session_token="concurrent")
    )
    with pytest.raises(ValueError, match="account_changed"):
        db.write_now(lambda c: imports.commit_on(c, d["id"], "admin", "sid", True, at))
    assert (
        db.read_now(
            lambda c: c.execute(
                "SELECT slot_id FROM accounts WHERE account_id=?", (aid,)
            ).fetchone()[0]
        )
        == ""
    )
    db.write_now(lambda c: imports.cancel_on(c, d["id"], "admin", "sid", at))
    d = db.write_now(
        lambda c: imports.create_on(c, "admin", "sid", aid, "plus", slot, True, at)
    )
    verified(db, d, at, aid)
    db.write_now(lambda c: imports.commit_on(c, d["id"], "admin", "sid", True, at))
    row = db.read_now(lambda c: accounts.get_on(c, aid))
    assert (
        row["slot_id"] == slot
        and row["slot_webchat_id"] == "plus-01"
        and row["client_profile_source"] == "linux-chrome"
    )
    assert json.loads(row["client_profile"])["platform"] == "Linux x86_64"


@pytest.mark.parametrize(
    "field,value,error",
    [
        ("timezone", "Asia/Tokyo", "timezone_mismatch"),
        ("device_id", "wrong", "device_mismatch"),
        ("fingerprint", "chrome145", "profile_invalid"),
        ("platform", "Win32", "linux_chrome_required"),
        ("viewport_width", 2000, "profile_invalid"),
    ],
)
def test_captured_profile_strict(field, value, error):
    from carpool.linux_chrome import capture_profile

    data = bundle()
    data["client_profile"][field] = value
    with pytest.raises(ValueError, match=error):
        capture_profile(data, "America/New_York")


def test_unknown_mapping_and_expired_slot_block_new_sales_but_legacy_direct_still_serves(db, at):
    from carpool import accounts, serviceability

    slot = seed_slot(db, at)
    add_account(db, "unknown")
    db.write_now(
        lambda c: c.execute(
            "UPDATE accounts SET slot_id='',egress_id=NULL WHERE account_id='unknown'"
        )
    )
    # Existing traffic keeps its credentials; the account is not sellable.
    assert db.read_now(lambda c: serviceability.serviceable_on(c, "unknown")) is not None
    assert db.read_now(lambda c: accounts.credentials_for_on(c, "unknown")) is not None
    assert db.read_now(lambda c: serviceability.get_on(c, "unknown")) is None
    assert all(r["account_id"] != "unknown" for r in db.read_now(serviceability.inventory_on))
    with pytest.raises(ValueError, match="mapping_confirmation_required"):
        db.write_now(
            lambda c: imports.create_on(
                c, "admin", "sid", "unknown", "plus", slot, True, at
            )
        )
    with pytest.raises(ValueError, match="slot_unavailable"):
        db.write_now(
            lambda c: imports.create_on(
                c, "admin", "sid", "", "plus", slot, True, at + 900
            )
        )


async def test_console_observability_and_import_csrf_no_secret_echo(client, db):
    import re
    from carpool import clock

    c, _ = client
    at = clock.now()
    slot = seed_slot(db, at)
    add_account(db, "known")
    db.write_now(
        lambda conn: conn.execute(
            "UPDATE accounts SET slot_id=? WHERE account_id=?", (slot, "known")
        )
    )
    for path in ("/fleet?view=vm", "/fleet", "/fleet/known", "/imports"):
        response = await c.get("/console" + path)
        assert response.status_code == 200
        assert "192.0.2.8" in response.text and "America/New_York" in response.text
        assert "NEVER_RENDER" not in response.text
    csrf = re.search(r'data-csrf="([^"]+)"', (await c.get("/console/fleet?view=vm")).text)[1]
    assert (
        await c.post("/console/slots/" + slot + "/probe", json={})
    ).status_code == 403
    response = await c.post(
        "/console/slots/" + slot + "/probe",
        json={"_csrf": csrf},
        headers={"Origin": "http://test"},
    )
    assert response.status_code == 303
    response = await c.post(
        "/console/imports",
        json={"_csrf": csrf, "tier": "plus", "slot_id": slot, "confirmed": "yes"},
        headers={"Origin": "http://test"},
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert "secret" not in (await c.get(location)).text
    response = await c.post(
        location + "/validate",
        json={"_csrf": csrf, "bundle": json.dumps(bundle())},
        headers={"Origin": "http://test"},
    )
    assert response.status_code == 303
    assert "synthetic-only" not in (await c.get(location + "?format=json")).text


def test_worker_panel_sync_allowlist_and_read_only_probe(db, at, monkeypatch, tmp_path):
    from carpool import chrome_worker, clock

    slot = seed_slot(db, at)
    (tmp_path / slot).mkdir()
    (tmp_path / slot / "account-pool.json").write_text(
        json.dumps({"accounts": ["plus-01"], "private": "NEVER_RENDER"})
    )
    monkeypatch.setattr(clock, "now", lambda: at + 1)
    paths = []

    def panel(cfg, path):
        paths.append(path)
        if path.endswith("fleet-status"):
            return {"items": [{"id": slot, "runtime_kind": "docker"}]}
        if path.endswith("proxies"):
            return {
                "proxies": [
                    {
                        "id": "azure",
                        "host": "proxy.test",
                        "port": 1080,
                        "scheme": "socks5",
                        "password": "NEVER_RENDER",
                        "geo": {"ip": "192.0.2.8", "timezone": "America/New_York"},
                    }
                ]
            }
        if path == "/admin/quota":
            return {
                "accounts": [
                    {
                        "account_id": "plus-01",
                        "vm_id": "plus-01",
                        "max_concurrency": 1,
                        "inflight": 1,
                        "email": "NEVER_RENDER",
                    }
                ]
            }
        if path == "/admin/vms/plus-01":
            return {
                "vm": {
                    "id": "plus-01",
                    "max_concurrency": 1,
                    "weight": 2,
                    "email": "NEVER_RENDER",
                }
            }
        return {
            "vm": {
                "id": slot,
                "name": "Plus",
                "status": "running",
                "schedulable": True,
                "proxy_id": "azure",
                "timezone": "America/New_York",
                "max_concurrency": 4,
                "weight": 1,
            }
        }

    cfg = {
        "vm2api": {"pool_config_root": str(tmp_path)},
        "slot_routes": {
            slot: {"relay_socks": "socks5h://relay.test:1080", "tiers": ["plus"]}
        },
    }
    monkeypatch.setattr(
        chrome_worker.chrome_transport,
        "route",
        lambda *a: {"timezone": "America/New_York", "proxy_id": "azure"},
    )
    chrome_worker.sync(db, cfg, read_panel=panel)
    row = db.read_now(lambda c: snapshots.get_on(c, slot, at + 1))
    assert (
        row["pool_members"] == [{"id": "plus-01", "concurrency": 1, "weight": 2.0}]
        and row["runtime_type"] == "docker"
        and row["inflight"] == 1
    )
    assert not any("/probe" in p for p in paths) and "NEVER_RENDER" not in json.dumps(
        row
    )

    def failed(*a):
        raise chrome_worker.PanelError("panel_read_failed")

    with pytest.raises(chrome_worker.PanelError):
        chrome_worker.sync(db, cfg, read_panel=failed)
    row = db.read_now(lambda c: snapshots.get_on(c, slot, at + 1))
    assert row["last_synced_at"] == at + 1 and row["last_error"] == "panel_read_failed"


def test_manual_scoped_jar_and_st_use_same_validation():
    from carpool.linux_chrome import manual_form, capture_profile

    data = bundle()
    fields = {
        "jar": json.dumps(data["cookies"]),
        "client_profile": json.dumps(data["client_profile"]),
        "session_token": "replacement-fixture",
        "exit_ip": data["exit_ip"],
    }
    profile, jar = capture_profile(manual_form(fields), "America/New_York")
    assert jar["__Secure-next-auth.session-token"] == "replacement-fixture"
    assert profile == data["client_profile"]
    with pytest.raises(ValueError, match="session_scope_required"):
        manual_form({**fields, "jar": "[]"})
    with pytest.raises(ValueError):
        manual_form({**fields, "jar": "[1]"})
    with pytest.raises(ValueError, match="timezone_mismatch"):
        capture_profile(manual_form(fields), "Asia/Tokyo")


def test_vm_timezone_is_not_evidence_of_proxy_timezone(db, at):
    row = snapshots.normalize({"id": "missing", "timezone": "Asia/Tokyo"})
    assert row["proxy_timezone"] == ""
    db.write_now(
        lambda c: snapshots.fail_on(c, "first-sync-failed", "panel_read_failed", at)
    )
    row = db.read_now(lambda c: snapshots.get_on(c, "first-sync-failed", at))
    assert (
        row["stale"]
        and row["last_synced_at"] == 0
        and row["last_error"] == "panel_read_failed"
    )


def test_periodic_sync_preserves_preview_but_route_change_fences(db, at):
    slot = seed_slot(db, at)
    d = db.write_now(
        lambda c: imports.create_on(c, "admin", "sid", "", "plus", slot, True, at)
    )
    verified(db, d, at)
    seed_slot(db, at + 60)
    assert db.read_now(lambda c: snapshots.get_on(c, slot, at + 60))["revision"] == 1
    db.write_now(
        lambda c: c.execute(
            "UPDATE slot_snapshots SET revision=revision+1 WHERE slot_id=?", (slot,)
        )
    )
    with pytest.raises(ValueError, match="slot_changed"):
        db.write_now(
            lambda c: imports.commit_on(c, d["id"], "admin", "sid", True, at + 60)
        )
    assert not db.read_now(lambda c: c.execute("SELECT 1 FROM accounts").fetchone())


def test_read_only_probe_refuses_egress_drift(db, at, monkeypatch):
    from carpool import chrome_worker

    slot = seed_slot(db, at)
    cfg = {"slot_routes": {slot: {"relay_socks": "socks5h://relay.test:1080"}}}
    monkeypatch.setattr(
        chrome_worker,
        "probe_egress",
        lambda proxy: {"exit_ip": "192.0.2.9", "timezone": "America/New_York"},
    )
    with pytest.raises(ValueError, match="egress_drift"):
        chrome_worker.probe(db, cfg, slot)
    assert (
        db.read_now(
            lambda c: c.execute(
                "SELECT exit_ip FROM egress WHERE egress_id='g-slot'"
            ).fetchone()[0]
        )
        == "192.0.2.8"
    )


@pytest.mark.parametrize("failure", [False, True])
def test_host_chrome_open_capture_validate_commit_or_rollback(
    db, at, monkeypatch, failure
):
    import sys
    from types import ModuleType
    from carpool import chrome_worker, clock

    monkeypatch.setattr(clock, "now", lambda: at)
    slot = seed_slot(db, at)
    d = db.write_now(
        lambda c: imports.create_on(c, "admin", "sid", "", "plus", slot, True, at)
    )
    calls = []

    async def transport(route, method, path, data=None, **kw):
        calls.append(path)
        return {"session_id": "a" * 32} if path == "/sessions" else bundle()

    monkeypatch.setattr(
        chrome_worker.chrome_transport,
        "route",
        lambda *a: {
            "base_url": "https://chrome.internal",
            "timezone": "America/New_York",
        },
    )
    monkeypatch.setattr(chrome_worker.chrome_transport, "request", transport)
    validator = ModuleType("mirror.import_validation")

    async def validate(data, profile, jar, proxy, aid, tier, ip):
        if failure:
            raise ValueError("guest_or_free")
        assert proxy == "socks5h://relay.test:1080" and tier == "plus" and not aid
        return {
            "identity": {
                "account_id": "detected",
                "email": "sample@example.test",
                "plan": "plus",
            },
            "profile": profile,
            "jar": jar,
            "exit_ip": ip,
        }

    validator.validate = validate
    monkeypatch.setitem(sys.modules, "mirror.import_validation", validator)

    def step(action):
        db.write_now(lambda c: imports.queue_on(c, d["id"], "admin", "sid", action, at))
        job = db.write_now(lambda c: snapshots.claim_on(c, at))
        chrome_worker.execute(db, {}, job)
        return db.read_now(lambda c: imports.get_on(c, d["id"], "admin", "sid", at))

    assert step("open")["state"] == "browser"
    row = step("capture")
    assert row["state"] == ("failed" if failure else "verified")
    assert "synthetic-only" not in json.dumps(imports.public(row))
    assert not db.read_now(lambda c: c.execute("SELECT 1 FROM accounts").fetchone())
    if failure:
        assert (
            not row["bundle_json"]
            and not row["verified_json"]
            and row["error"] == "guest_or_free"
        )
    else:
        assert (
            db.write_now(
                lambda c: imports.commit_on(c, d["id"], "admin", "sid", True, at)
            )
            == "detected"
        )
    assert calls == ["/sessions", "/sessions/" + "a" * 32 + "/capture"]


async def test_batch_keeps_valid_items_and_never_commits(client, db):
    import re
    from carpool import clock

    c, _ = client
    slot = seed_slot(db, clock.now())
    csrf = re.search(r'data-csrf="([^"]+)"', (await c.get("/console/imports")).text)[1]
    items = [
        {"tier": "plus", "slot": "missing", "confirmed": True},
        {"tier": "plus", "slot": slot, "confirmed": True, "bundle": bundle()},
    ]
    response = await c.post(
        "/console/imports/batch",
        json={"_csrf": csrf, "items": json.dumps(items)},
        headers={"Origin": "http://test"},
    )
    assert response.status_code == 200 and "synthetic-only" not in response.text
    for field in ("192.0.2.8", "America/New_York", slot, "plus", "ST 状态", "待验证"):
        assert field in response.text
    assert (
        db.read_now(
            lambda c: c.execute("SELECT COUNT(*) FROM chrome_imports").fetchone()[0]
        )
        == 1
    )
    assert not db.read_now(lambda c: c.execute("SELECT 1 FROM accounts").fetchone())


@pytest.mark.parametrize("claimed", [False, True])
def test_cancelled_host_job_clears_private_preview_and_releases_lock(db, at, claimed):
    from carpool.console import batch

    slot = seed_slot(db, at)
    d = db.write_now(lambda c: imports.create_on(c, "admin", "sid", "", "plus", slot, True, at))
    job_id = db.write_now(lambda c: imports.queue_on(c, d["id"], "admin", "sid", "validate", at, bundle()))
    job = db.write_now(lambda c: snapshots.claim_on(c, at)) if claimed else None
    db.write_now(lambda c: batch.cancel_on(c, job_id, "admin", at + 1))
    assert db.write_now(lambda c: snapshots.claim_on(c, at + 2)) is None
    row = db.read_now(lambda c: c.execute("SELECT * FROM chrome_imports WHERE id=?", (d["id"],)).fetchone())
    assert row["state"] == "cancelled" and not row["bundle_json"] and not row["verified_json"]
    assert db.read_now(lambda c: c.execute("SELECT state FROM jobs WHERE job_id=?", (job_id,)).fetchone()[0]) == "cancelled"
    assert db.read_now(lambda c: c.execute("SELECT state FROM job_items WHERE job_id=?", (job_id,)).fetchone()[0]) == "cancelled"
    if job:
        assert not db.read_now(lambda c: snapshots.current_on(c, job, at + 2))


def test_host_lease_exhaustion_is_recoverable_and_does_not_block_sync(db, at):
    slot = seed_slot(db, at)
    d = db.write_now(lambda c: imports.create_on(c, "admin", "sid", "", "plus", slot, True, at))
    job_id = db.write_now(lambda c: imports.queue_on(c, d["id"], "admin", "sid", "validate", at, bundle()))
    db.write_now(lambda c: c.execute("UPDATE jobs SET state='running',attempts=3,lease_until=? WHERE job_id=?", (at + 1, job_id)))
    assert db.write_now(lambda c: snapshots.claim_on(c, at + 2)) is None
    row = db.read_now(lambda c: imports.get_on(c, d["id"], "admin", "sid", at + 2))
    assert row["state"] == "failed" and row["error"] == "job_lease_exhausted" and not row["bundle_json"]
    replacement = db.write_now(lambda c: imports.queue_on(c, d["id"], "admin", "sid", "validate", at + 2, bundle()))
    assert replacement != job_id


async def test_websocket_gate_origin_session_token_replay_and_capture(
    client, db, monkeypatch
):
    import asyncio
    import re
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect
    from carpool import clock

    c, app = client
    slot = seed_slot(db, clock.now())
    csrf = re.search(r'data-csrf="([^"]+)"', (await c.get("/console/imports")).text)[1]
    response = await c.post(
        "/console/imports",
        json={"_csrf": csrf, "tier": "plus", "slot_id": slot, "confirmed": "yes"},
        headers={"Origin": "http://test"},
    )
    path = response.headers["location"]
    key = path.rsplit("/", 1)[1]
    db.write_now(
        lambda conn: conn.execute(
            "UPDATE chrome_imports SET state='browser',chrome_session=? WHERE id=?",
            ("b" * 32, key),
        )
    )
    from carpool import chrome_transport

    monkeypatch.setattr(
        chrome_transport,
        "route",
        lambda *a: {"base_url": "https://chrome.internal", "api_key": "fixture"},
    )

    class Upstream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def send(self, data):
            pass

        def __aiter__(self):
            return self.messages()

        async def messages(self):
            yield b"RFB 003.008\n"
            await asyncio.Event().wait()

    monkeypatch.setattr("websockets.asyncio.client.connect", lambda *a, **k: Upstream())
    with TestClient(app, base_url="http://test") as browser:
        with pytest.raises(WebSocketDisconnect):
            with browser.websocket_connect(
                path + "/vnc", headers={"Origin": "http://test"}
            ):
                pass
        headers = {
            "Origin": "http://test",
            "Cookie": "; ".join(k + "=" + v for k, v in c.cookies.items()),
        }
        with pytest.raises(WebSocketDisconnect):
            with browser.websocket_connect(
                path + "/vnc", headers={**headers, "Origin": "http://attacker.test"}
            ):
                pass
        token = (
            await c.post(
                path + "/vnc-token",
                json={"_csrf": csrf},
                headers={"Origin": "http://test"},
            )
        ).json()["token"]
        with browser.websocket_connect(path + "/vnc", headers=headers) as ws:
            ws.send_json({"token": token})
            assert ws.receive_bytes() == b"RFB 003.008\n"
            # Capturing revokes the live interactive socket even before VM export.
            db.write_now(
                lambda conn: conn.execute(
                    "UPDATE chrome_imports SET state='validating',vnc_connected=0 WHERE id=?",
                    (key,),
                )
            )
            with pytest.raises(WebSocketDisconnect):
                ws.receive_bytes()
        with browser.websocket_connect(path + "/vnc", headers=headers) as ws:
            ws.send_json({"token": token})
            with pytest.raises(WebSocketDisconnect):
                ws.receive_bytes()


def test_imported_slot_route_is_shared_by_selling_and_serving(db, at, monkeypatch):
    from carpool import serviceability, accounts, clock
    monkeypatch.setattr(clock,'now',lambda:at)

    slot = seed_slot(db, at)
    d = db.write_now(
        lambda c: imports.create_on(c, "admin", "sid", "", "plus", slot, True, at)
    )
    verified(db, d, at)
    aid = db.write_now(
        lambda c: imports.commit_on(c, d["id"], "admin", "sid", True, at)
    )
    serving=db.read_now(lambda c: accounts.credentials_for_on(c, aid))
    assert serving
    assert db.read_now(lambda c: serviceability.inventory_on(c))
    db.write_now(
        lambda c: c.execute(
            "UPDATE slot_snapshots SET egress_id='different-relay' WHERE slot_id=?",
            (slot,),
        )
    )
    # A changed observation blocks new sales, without publishing that route or
    # withdrawing the approved credentials from existing seats.
    assert db.read_now(lambda c: accounts.credentials_for_on(c, aid)) == serving
    assert db.read_now(lambda c: serviceability.inventory_on(c)) == []


def test_upgrade_legacy_free_requires_explicit_profile_and_verified_commit(db, at):
    slot = seed_slot(db, at)
    aid = 'legacy-free-upgrade'
    add_account(db, aid)
    db.write_now(lambda c: c.execute("UPDATE accounts SET tier='free',purpose='free',slot_id='',egress_id=NULL WHERE account_id=?", (aid,)))
    for confirmed, profile in ((False, 'plus-01'), (True, '')):
        with pytest.raises(ValueError):
            db.write_now(lambda c: imports.create_on(c, 'admin', 'sid', aid, 'plus', slot, confirmed, at, profile))
    draft = db.write_now(lambda c: imports.create_on(c, 'admin', 'sid', aid, 'plus', slot, True, at, 'plus-01'))
    assert db.read_now(lambda c: c.execute('SELECT tier FROM accounts WHERE account_id=?', (aid,)).fetchone()[0]) == 'free'
    with pytest.raises(ValueError):
        db.write_now(lambda c: imports.commit_on(c, draft['id'], 'admin', 'sid', True, at))
    verified(db, draft, at, account=aid)
    assert db.write_now(lambda c: imports.commit_on(c, draft['id'], 'admin', 'sid', True, at)) == aid
    row = db.read_now(lambda c: c.execute('SELECT tier,slot_id,slot_webchat_id FROM accounts WHERE account_id=?', (aid,)).fetchone())
    assert tuple(row) == ('plus', slot, 'plus-01')
