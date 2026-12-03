"""Read-only onboarding validation through a disposable, slot-routed Gate."""

import asyncio
import json
import re
from typing import get_args

from curl_cffi.requests.impersonate import BrowserTypeLiteral

from .config import Settings
from .identity import Client
from .upstream import Gate

CHECK_PATH = "/backend-api/accounts/check/v4-2023-04-27"


class Rejected(ValueError):
    """Fixed reason code plus an allowlisted identity for the owning admin preview."""
    def __init__(self, code, actual=None):
        super().__init__(code)
        self.actual = actual or {}


async def validate(
    bundle, profile, jar, proxy, expected_id, tier, exit_ip, *, gate_factory=Gate, expected_email="", allow_free=False
):
    if not proxy or not proxy.startswith("socks5h://"):
        raise Rejected("slot_egress_missing")
    if profile["fingerprint"] not in get_args(BrowserTypeLiteral):
        raise Rejected("chrome_version_unsupported")
    gate = gate_factory(
        Settings(
            upstream_origin="https://chatgpt.com",
            proxy=proxy,
            cookies=jar,
            cookie_expires=getattr(jar, "expires", {}),
            user_agent=profile["user_agent"],
            originator="chatgpt.com",
            fingerprint=profile["fingerprint"],
            client=Client.from_payload(profile),
            locale=profile["locale"],
            account_id=expected_id,
            plan_type=tier,
        )
    )

    async def fetch_bounded(path, bearer="", text=False):
        headers = {
            "Cookie": gate.cookies(),
            "User-Agent": profile["user_agent"],
            "Accept": "text/plain" if text else "application/json",
            "Accept-Language": profile["locale"],
            "oai-device-id": profile["device_id"],
        }
        if bearer:
            headers["Authorization"] = "Bearer " + bearer
        response = await gate.open(
            method="GET", url="https://chatgpt.com" + path, headers=headers, body=b""
        )
        try:
            if response.status != 200:
                raise Rejected("upstream_http_" + str(response.status))
            body = bytearray()
            async for chunk in response.stream():
                body.extend(chunk)
                if len(body) > 1048576:
                    raise Rejected("upstream_response_too_large")
            return body.decode() if text else json.loads(body)
        finally:
            await response.close()

    async def fetch(path, bearer="", text=False):
        # Five reads plus a 120s capture remain inside the host's 300s lease.
        async with asyncio.timeout(25):
            return await fetch_bounded(path, bearer, text)

    try:
        session = await fetch("/api/auth/session")
        actual = session.get("account", {}).get("id", "")
        user = session.get("user", {}).get("id", "")
        if session.get("error") or not actual or not user:
            raise Rejected("session_dead")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", actual):
            raise Rejected("identity_invalid")
        token = session.get("accessToken", "")
        me = await fetch("/backend-api/me", token)
        email = me.get("email", "")
        invalid_identity = (
            not isinstance(email, str)
            or not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+", email)
            or len(email) > 254
            or me.get("id") != user
            or me.get("account_id", actual) != actual
            or str(me.get("id", "")).startswith("ua-")
        )
        check = await fetch(CHECK_PATH, token)
        entry = check.get("accounts", {}).get(actual, {})
        account = entry.get("account", {})
        plan = account.get("plan_type") or entry.get("entitlement", {}).get(
            "subscription_plan"
        )
        observed_identity = {"account_id": actual, "email": email, "plan": plan if isinstance(plan, str) and re.fullmatch(r"[a-z_]{1,40}", plan) else "unknown"}
        if invalid_identity:
            safe_email = email if isinstance(email, str) and re.fullmatch(r"[^\s@<>]+@[^\s@<>]+", email) and len(email) <= 254 else ""
            me_id = me.get("account_id", actual)
            observed_identity.update(email=safe_email, account_id=me_id if isinstance(me_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", me_id) else "unknown")
            raise Rejected("guest_or_identity_missing", observed_identity)
        if expected_id and expected_id != actual:
            raise Rejected("account_mismatch", observed_identity)
        if expected_email and expected_email.casefold() != email.casefold():
            raise Rejected("email_mismatch", observed_identity)
        if not plan or plan == "guest" or (plan == "free" and not (allow_free and tier == "free")):
            raise Rejected("guest_or_free", observed_identity)
        if plan != tier:
            raise Rejected("plan_mismatch", observed_identity)
        conversations = await fetch("/backend-api/conversations?limit=1", token)
        if not isinstance(conversations, dict) or not isinstance(
            conversations.get("items"), list
        ):
            raise Rejected("conversations_invalid")
        trace = await fetch("/cdn-cgi/trace", text=True)
        observed = dict(
            line.split("=", 1) for line in trace.splitlines() if "=" in line
        ).get("ip", "")
        if not observed or observed != exit_ip:
            raise Rejected("exit_ip_mismatch")
        fresh = gate.jar.snapshot()
        if fresh.get("oai-did") != profile["device_id"]:
            raise Rejected("device_mismatch")
        if not any(k.startswith("__Secure-next-auth.session-token") for k in fresh):
            raise Rejected("session_dead")
        claimed = bundle.get("upstream_identity")
        if claimed is not None and claimed != {"account_id": actual, "user_id": user}:
            raise Rejected("account_mismatch")
        return {
            "identity": {
                "account_id": actual,
                "user_id": user,
                "email": email,
                "plan": plan,
            },
            "profile": profile,
            "jar": fresh,
            "cookie_expires": gate.jar.expiry_snapshot(),
            "exit_ip": observed,
        }
    except Rejected:
        raise
    except Exception:
        raise Rejected("validation_failed") from None
    finally:
        await gate.aclose()
