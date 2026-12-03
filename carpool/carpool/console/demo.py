"""Local synthetic 400-account acceptance server. No production credentials."""

import json
import os
import secrets
from pathlib import Path


def main():
    import uvicorn

    from .. import accounts, admins, app, clock, offers, orders, users
    from ..logging import Event, Span, write_on
    from . import health2

    if (
        app.settings.entry_key
        or not app.settings.public_origin.startswith("http://127.0.0.1:")
        or Path(app.settings.db_path).name != "demo.db"
    ):
        raise RuntimeError("Demo requires loopback, a demo.db path and no entry key")
    now = clock.now()
    app.db.migrate()
    app.db.write_now(offers.sync_on)
    credentials = Path(os.environ["CONSOLE_DEMO_LOGIN"])
    password = secrets.token_urlsafe(24)

    def seed(c):
        admin = c.execute(
            "SELECT admin_id FROM admins WHERE username='demo'"
        ).fetchone()
        if admin:
            admins.set_password_on(c, admin[0], password)
        else:
            admins.create_on(c, "demo", password)
        c.execute(
            "INSERT OR IGNORE INTO egress(egress_id,label,url,created_at,exit_ip,timezone) VALUES ('local','本地演示出口','',?,'192.0.2.1','Asia/Tokyo')",
            (now,),
        )
        for i in range(400):
            acc = f"demo-{i:03}"
            accounts.add_on(
                c,
                acc,
                tier="plus" if i % 3 else "pro",
                egress_id="local",
                at=now - i * 10,
            )
            profile = {
                "user_agent": "Mozilla/5.0 Chrome/145.0.0.0",
                "fingerprint": "chrome145",
                "screen": [1920, 1080],
                "viewport": [1470, 956],
                "timezone": "Asia/Tokyo",
                "device_id": f"demo-device-{i}",
            }
            c.execute(
                "UPDATE accounts SET client_profile=?,client_profile_at=?,tags=? WHERE account_id=?",
                (
                    json.dumps(profile),
                    now,
                    json.dumps(
                        ["演示", "重点"] if i < 10 else ["演示"], ensure_ascii=False
                    ),
                    acc,
                ),
            )
            if not c.execute(
                "SELECT 1 FROM account_credentials WHERE account_id=?", (acc,)
            ).fetchone():
                accounts.put_credentials_on(
                    c, acc, session_token="synthetic-local-only", at=now
                )
            health2.record_on(
                c,
                acc,
                {"page": 200, "api": 200, "signed_in": True, "exit_ip": "192.0.2.1"},
                now,
            )
        for i in range(6):
            email = f"console-demo-{i}@example.test"
            if c.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
                continue
            uid = users.create_on(c, email, "unused-local-demo", at=now)
            order = orders.create_on(c, uid, offers.offer_id_of("plus", 3, 30), now)
            orders.pay_on(
                c, order.order_id, f"demo-payment-{i}", order.amount_minor, now
            )
        broken = [
            r[0]
            for r in c.execute(
                "SELECT DISTINCT account_id FROM seat_bindings WHERE state='active'"
            )
        ]
        for acc in broken:
            for n in range(3):
                health2.record_on(
                    c, acc, {"page": 403, "api": 403, "challenge": True}, now + n
                )
        trace = "0123456789abcdef"
        write_on(
            c,
            [
                Event(
                    "mirror",
                    "upstream",
                    "upstream.response",
                    ok=0,
                    trace_id=trace,
                    account_id=broken[0] if broken else "demo-001",
                    error_class="cf_challenge",
                    status=403,
                    at=now,
                ),
                Span(now, trace, 2, "upstream", "headers", 403, 2150, "cf_challenge"),
            ],
        )

    app.db.write_now(seed)
    credentials.write_text(json.dumps({"username": "demo", "password": password}))
    credentials.chmod(0o600)
    uvicorn.run(
        app.app,
        host="127.0.0.1",
        port=int(os.environ.get("CARPOOL_PORT", "8918")),
        log_level="warning",
        access_log=False,
    )


if __name__ == "__main__":
    main()
