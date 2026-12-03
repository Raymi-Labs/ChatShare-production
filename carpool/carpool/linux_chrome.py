"""Strict captured identity; no templates, guessed dimensions or device IDs."""

import json
import math
import re
from dataclasses import asdict

from . import export_validation, identity

# Kept in sync with pinned mirror curl_cffi==0.16.3; validation also checks the
# installed runtime's BrowserTypeLiteral before opening any upstream connection.
CHROME_MAJORS = frozenset(
    (99, 100, 101, 104, 107, 110, 116, 119, 120, 123, 124, 131, 136, 142, 145, 146, 150)
)


def capture_profile(bundle, timezone):
    jar = export_validation.validate_cookies(bundle)
    raw = bundle.get("client_profile")
    if not isinstance(raw, dict):
        raise ValueError("profile_missing")
    try:
        profile = identity.Profile(**raw)
        profile.validate()
    except (TypeError, ValueError):
        raise ValueError("profile_invalid") from None
    match = re.search(r"Chrome/(\d+)\.", profile.user_agent)
    if (
        not match
        or "Linux" not in profile.user_agent
        or "Android" in profile.user_agent
        or "Edg/" in profile.user_agent
        or not profile.platform.startswith("Linux")
    ):
        raise ValueError("linux_chrome_required")
    major = int(match[1])
    if major not in CHROME_MAJORS or profile.fingerprint != f"chrome{major}":
        raise ValueError("chrome_version_unsupported")
    if profile.timezone != timezone:
        raise ValueError("timezone_mismatch")
    if not jar.get("oai-did") or profile.device_id != jar["oai-did"]:
        raise ValueError("device_mismatch")
    for k in (
        "screen_width",
        "screen_height",
        "viewport_width",
        "viewport_height",
        "hardware_concurrency",
    ):
        if type(raw.get(k)) is not int or raw[k] <= 0:
            raise ValueError("profile_invalid")
    if (
        not isinstance(profile.pixel_ratio, (float, int))
        or not math.isfinite(profile.pixel_ratio)
        or profile.pixel_ratio <= 0
        or profile.viewport_width > profile.screen_width
        or profile.viewport_height > profile.screen_height
    ):
        raise ValueError("profile_invalid")
    return asdict(profile), jar


def manual_bundle(data):
    """Manual input must preserve schema-v2 cookie scope and captured profile.

    A bare jar cannot prove domain/path/expiry. It is intentionally not upgraded
    into a pretend browser export; admins paste the capture agent's bundle.
    """
    if not isinstance(data, dict) or data.get("schema_version") != 2:
        raise ValueError("scoped_bundle_required")
    return data


def manual_form(form):
    """ST can replace values only in explicitly supplied scoped cookie rows."""
    if form.get("bundle"):
        return manual_bundle(json.loads(form["bundle"]))
    if form.get("session_token") and not form.get("jar") and not form.get("client_profile"):
        token = str(form["session_token"]).strip()
        if not token or len(token) > 32000:
            raise ValueError("session_invalid")
        return {"session_token": token}
    cookies = json.loads(form.get("jar") or "[]")
    profile = json.loads(form.get("client_profile") or "{}")
    if (
        not isinstance(cookies, list)
        or not isinstance(profile, dict)
        or any(not isinstance(c, dict) for c in cookies)
    ):
        raise ValueError("scoped_bundle_required")
    token = str(form.get("session_token") or "")
    if token:
        parts = token.removeprefix("sess-").split("|||")
        names = (
            [export_validation.SESSION]
            if len(parts) == 1
            else [export_validation.SESSION + "." + str(i) for i in range(len(parts))]
        )
        existing = {
            c.get("name")
            for c in cookies
            if isinstance(c, dict)
            and str(c.get("name", "")).startswith(export_validation.SESSION)
        }
        if existing != set(names):
            raise ValueError("session_scope_required")
        values = dict(zip(names, parts, strict=False))
        cookies = [
            {**c, "value": values[c["name"]]} if c.get("name") in values else c
            for c in cookies
        ]
    return {
        "schema_version": 2,
        "cookies": cookies,
        "client_profile": profile,
        "exit_ip": str(form.get("exit_ip", "")),
    }


def replace_session(bundle, token):
    """Use a real runtime capture for device/egress, then validate pasted ST there."""
    parts = token.strip().removeprefix("sess-").split("|||")
    if not parts or not all(parts) or len(parts) > 20:
        raise ValueError("session_invalid")
    name = export_validation.SESSION
    cookies = [c for c in bundle["cookies"] if c["name"] != name and not c["name"].startswith(name + ".")]
    for i, value in enumerate(parts):
        cookies.append({"name": name if len(parts) == 1 else name + "." + str(i), "value": value,
                        "domain": ".chatgpt.com", "path": "/", "expires": -1, "secure": True, "httpOnly": True})
    return {**bundle, "cookies": cookies}
