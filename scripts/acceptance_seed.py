#!/usr/bin/env python3
"""Seed the persistent acceptance fixtures (``docs/BROWSER_ACCEPTANCE.md`` §1.5).

WHY THIS IS A SEPARATE THING FROM ``utils/acceptance_fixtures.py``
------------------------------------------------------------------
That module injects **process-local** state (circuit breakers, probe occupancy,
node tri-state) because those live only in the serving process's memory. This
script seeds **persistent** state (rows and the routing config) which the server
reads from disk on demand -- a completely different mechanism, so it is a
different tool.

Both exist for the same reason: the acceptance document says fixtures are
provided by the builder, and the acceptance agent may not write to the database
itself. Writing rows by hand to make a page look right would destroy the only
evidence the page can produce.

WHAT IT SEEDS
-------------
  F3   >=3 Plus accounts + >=1 Pro account   -- capacity matrix, pool list baseline
  F7   an expired seat still inside its retention window   -- D4
  F8   an account carrying a live seat binding             -- B6 delete-refusal
  F12  proxies pointing at unreachable addresses           -- timeout rendering

F1 / F2 are produced by walking the product (register, pay, submit).
F9 can optionally seed a pending order for an already registered acceptance user
via ACCEPTANCE_PENDING_EMAIL when mock payment settles immediately.
F10 optionally uses ACCEPTANCE_FAILED_ORDER_ID with ACCEPTANCE_PENDING_EMAIL.
ACCEPTANCE_USER_PASSWORD optionally sets synthetic F7/F8 login passwords.

SAFETY
------
Refuses to run when ``APP_ENV`` is production. Idempotent: every identifier is
fixed and prefixed, so re-running overwrites rather than piling up. It prints a
summary of what it did and never prints credentials -- the synthetic proxy
passwords below exist only so the redaction paths have something to hide.
"""

from __future__ import annotations

import os
import hashlib
import secrets
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils import configs, plans, store  # noqa: E402
from utils import routing as routing_mod  # noqa: E402

PREFIX = "acc-"
DAY = 86400

# Synthetic proxy credentials. Real-looking only so that the "must not be echoed"
# assertions in the acceptance scenarios have something to fail on.
_DEAD_PROXY_1 = "socks5h://accuser:accpass@127.0.0.1:1"
_DEAD_PROXY_2 = "http://accuser:accpass@127.0.0.1:2"


def _refuse_in_production() -> None:
    if configs.app_env in ("production", "prod"):
        sys.stderr.write(
            "refusing to seed: APP_ENV=%s. These fixtures create accounts, orders and\n"
            "proxy entries; they must never touch a production database.\n"
            % configs.app_env
        )
        raise SystemExit(2)


def _plan_or_die(plan_id: str) -> dict:
    detail = plans.plan_detail(plan_id)
    if not detail:
        # Fail loudly rather than seeding a row nothing can interpret: a bogus
        # plan id would surface later as a mysterious empty card.
        raise SystemExit(f"unknown plan id {plan_id!r}; check utils/plans.py")
    return detail


def _paid_order(email: str, order_id: str, plan_id: str, expires_at: int,
                created_at: int) -> None:
    """A paid order with an explicit window.

    ``create_order`` has no expiry parameter and ``settle_order`` computes it
    from *now*, so the window is written directly afterwards -- the same thing
    the test helpers do when they need a specific point in time.
    """
    if store.get_order(order_id) is None:
        store.create_order(order_id, email, plan_id, "39.00", status="pending",
                           payment_provider="mock", payment_method="mock", currency="CNY")
    store.settle_order(order_id)
    with store._WRITE_LOCK, store._connect() as conn:
        conn.execute("UPDATE orders SET expires_at=?, created_at=? WHERE order_id=?",
                     (expires_at, created_at, order_id))


def seed_pool_accounts() -> list:
    """F3: a pool with enough accounts to make capacity and lists meaningful."""
    _refuse_in_production()
    made = []
    now = int(time.time())
    for index, plan_type in enumerate(("plus", "plus", "plus", "pro"), start=1):
        token = f"{PREFIX}pool-{plan_type}-{index}"
        store.upsert_account(token, plan_type=plan_type, status="healthy",
                             note="acceptance fixture (F3)")
        # These identifiers are synthetic. This is fixture evidence, not an
        # upstream observation, and must never qualify real account credentials.
        if not store.set_memory_policy(token, {
            "status": "ok", "reason": "acceptance_fixture_only", "adapter": "legacy",
            "settings": {"sunshine": False, "moonshine": False},
        }, now):
            raise SystemExit("failed to persist synthetic pool memory fixture")
        made.append({"token": token, "plan_type": plan_type})
    return made


def seed_seats() -> list:
    """F7 + F8: one live seat binding, one expired-but-still-in-retention seat.

    The retention window is not invented here -- it comes from
    ``seed_lifecycle.retention_days``, so F7 stays correct if that policy moves.
    """
    from utils.seed_lifecycle import retention_days

    made = []
    now = int(time.time())
    password_fields = {}
    password = os.environ.get("ACCEPTANCE_USER_PASSWORD", "")
    if password:
        if len(password) < 8:
            raise SystemExit("ACCEPTANCE_USER_PASSWORD must contain at least 8 characters")
        salt = secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 100_000)
        password_fields["password_hash"] = f"pbkdf2_sha256$100000${salt.hex()}${digest.hex()}"

    # F8 -- live window: plenty of time left, seat is in use.
    plan_id = "plus-shared-1m"
    detail = _plan_or_die(plan_id)
    active_expiry = now + 20 * DAY
    _paid_order(f"{PREFIX}active@example.test", f"{PREFIX}ord-active", plan_id,
                expires_at=active_expiry, created_at=active_expiry - detail["days"] * DAY)
    store.upsert_user_auth(f"{PREFIX}active@example.test", seed=f"{PREFIX}seed-active",
                           status="active", tier_id="plus", **password_fields)
    store.upsert_user(f"{PREFIX}seed-active", plan_type="plus", status="active",
                      current_account=f"{PREFIX}pool-plus-1")
    made.append({"fixture": "F8", "email": f"{PREFIX}active@example.test",
                 "expires_at": active_expiry})

    # F7 -- expired, still holding: expiry inside the retention window that the
    # window length itself is derived from.
    period_days = detail["days"]
    hold_days = retention_days(period_days)
    if hold_days <= 0:
        raise SystemExit(
            f"{plan_id} has a zero-day retention window, so it cannot produce a "
            "holding seat; pick a longer plan for F7"
        )
    expired_at = now - DAY
    _paid_order(f"{PREFIX}holding@example.test", f"{PREFIX}ord-holding", plan_id,
                expires_at=expired_at, created_at=expired_at - period_days * DAY)
    store.upsert_user_auth(f"{PREFIX}holding@example.test", seed=f"{PREFIX}seed-holding",
                           status="holding", tier_id="plus", **password_fields)
    store.upsert_user(f"{PREFIX}seed-holding", plan_type="plus", status="holding",
                      current_account=f"{PREFIX}pool-plus-2")
    made.append({"fixture": "F7", "email": f"{PREFIX}holding@example.test",
                 "expires_at": expired_at, "hold_until": expired_at + hold_days * DAY})
    return made


def seed_dead_proxies() -> list:
    """F12: exits that cannot be reached, so 'timeout' has something to be."""
    config = routing_mod.get_routing_config()
    proxies = config.setdefault("proxies", [])
    added = []
    for index, url in enumerate((_DEAD_PROXY_1, _DEAD_PROXY_2), start=1):
        name = f"{PREFIX}dead-{index}"
        existing = next((p for p in proxies if p.get("proxy_url") == url), None)
        if existing:
            existing["name"] = name
        else:
            proxies.append({"id": f"{PREFIX}proxy-{index}", "name": name, "proxy_url": url})
        added.append({"name": name})
    routing_mod.save_routing_config(config)
    return added


def main() -> int:
    _refuse_in_production()
    store.init_db()

    pools = seed_pool_accounts()
    seats = seed_seats()
    proxies = seed_dead_proxies()
    pending_email = os.environ.get("ACCEPTANCE_PENDING_EMAIL", "").strip().lower()
    if pending_email:
        if not store.get_user_auth(pending_email):
            raise SystemExit("ACCEPTANCE_PENDING_EMAIL must identify a registered acceptance user")
        pending_id = os.environ.get("ACCEPTANCE_PENDING_ORDER_ID", PREFIX + "ord-pending").strip()
        if not pending_id.startswith(PREFIX) or len(pending_id) > 80 or not all(c.isalnum() or c in "-_" for c in pending_id):
            raise SystemExit("ACCEPTANCE_PENDING_ORDER_ID must be an acc-prefixed safe identifier")
        if store.get_order(pending_id) is None:
            store.create_order(pending_id, pending_email, "plus-shared-1d", "2",
                               payment_provider="mock", payment_method="mock", currency="CNY")

    failed_id = os.environ.get("ACCEPTANCE_FAILED_ORDER_ID", "").strip()
    if failed_id:
        if not pending_email:
            raise SystemExit("ACCEPTANCE_FAILED_ORDER_ID requires ACCEPTANCE_PENDING_EMAIL")
        if not failed_id.startswith(PREFIX) or len(failed_id) > 80 or not all(c.isalnum() or c in "-_" for c in failed_id):
            raise SystemExit("ACCEPTANCE_FAILED_ORDER_ID must be an acc-prefixed safe identifier")
        if store.get_order(failed_id) is None:
            store.create_order(failed_id, pending_email, "plus-shared-1d", "2", status="failed",
                               payment_provider="mock", payment_method="mock", currency="CNY")

    # Summary only. No tokens-with-credentials, no passwords -- the dead-proxy
    # URLs above never reach stdout.
    print("seeded acceptance fixtures")
    print(f"  F3  pool accounts : {len(pools)} "
          f"({sum(1 for p in pools if p['plan_type'] == 'plus')} plus, "
          f"{sum(1 for p in pools if p['plan_type'] == 'pro')} pro)")
    for seat in seats:
        print(f"  {seat['fixture']} {seat['email']} expires_at={seat['expires_at']}"
              + (f" hold_until={seat['hold_until']}" if "hold_until" in seat else ""))
    print(f"  F12 unreachable proxies: {len(proxies)}")
    print("\nF1/F2 are produced by walking the product (A1-A4). F9/F10 are optional.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
