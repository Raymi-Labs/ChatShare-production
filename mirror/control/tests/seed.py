from mirror_control import slot_observability as snapshots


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

def grant_lease(db,at):
    from mirror_control import access
    from mirror_control import public_benefit as runtime
    grant=db.write_now(lambda c:access.create_on(c,'test','subject','plus',at+86400,'request',at))
    return db.read_now(lambda c:runtime._lease(c.execute('SELECT * FROM pb_leases WHERE lease_id=?',(grant['grant_id'],)).fetchone()))
