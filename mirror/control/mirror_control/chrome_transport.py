"""Private Chrome service configuration and bounded transport, never browser URLs."""

import asyncio
import json
import os
import stat

import httpx

from .private_endpoint import allowed

REQUEST_TIMEOUT = 120

def load(path=None):
    path = path or os.environ.get("MIRROR_CHROME_CONFIG", "")
    if not path:
        raise ValueError("chrome_not_configured")
    info = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError("chrome_config_permissions")
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("chrome_config_invalid")
    return data


def route(slot_id, path=None):
    data = load(path).get("slots", {}).get(slot_id)
    if not isinstance(data, dict):
        raise ValueError("chrome_route_missing")
    base = str(data.get("base_url", "")).rstrip("/")
    if not allowed(base, data.get("bridge_host", ""), data.get("trusted_authorities", ())) or not data.get("api_key") or not data.get("timezone"):
        raise ValueError("chrome_route_invalid")
    return {**data, "base_url": base}


async def request(route, method, path, data=None, *, binary=False):
    timeout = 240 if path.endswith("/import-session") else REQUEST_TIMEOUT
    try:
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(
                trust_env=False, timeout=timeout, follow_redirects=False
            ) as client:
                async with client.stream(
                    method,
                    route["base_url"] + path,
                    headers={"Authorization": "Bearer " + route["api_key"]},
                    json=data,
                ) as response:
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        content.extend(chunk)
                        if len(content) > 2_000_000:
                            raise ValueError("chrome_response_too_large")
                    if response.status_code != 200:
                        try:
                            payload = json.loads(content)
                            code = payload.get('error') if isinstance(payload, dict) else None
                        except ValueError:
                            code = None
                        if path.endswith('/import-session') and response.status_code == 502 and code in {
                            'import_open_failed','import_inject_failed','import_persist_failed','import_reopen_failed','import_capture_failed'}:
                            raise ValueError(code)
                        expected = {409:'profile_busy',422:'chrome_config_invalid',
                                    502:'chrome_runtime_failed',504:'chrome_service_timeout'}
                        if code == expected.get(response.status_code) and code:
                            raise ValueError(code)
                        raise ValueError("chrome_service_http_" + str(response.status_code))
                    return bytes(content) if binary else json.loads(content)
    except TimeoutError:
        raise ValueError("chrome_service_timeout") from None
    except httpx.HTTPError:
        raise ValueError("chrome_service_unreachable") from None


def require_slot_route(route, slot):
    """Validate import metadata without reading credentials or changing bindings.

    Static-upstream runtimes do not require a proxy ID. A nonempty route ID,
    however, must match even when the snapshot ID is accidentally empty.
    """
    if route.get("timezone") != slot["proxy_timezone"]:
        raise ValueError("timezone_route_mismatch")
    if route.get("proxy_id") and route["proxy_id"] != slot["proxy_id"]:
        raise ValueError("proxy_route_mismatch")


def runtime_ready(route):
    """Probe the runtime health endpoint; static route configuration is not readiness."""
    try:
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=3) as client:
            response = client.get(route["base_url"] + "/health", headers={"Authorization": "Bearer " + route["api_key"]})
            if response.status_code != 200 or len(response.content) > 65536:
                return False
            data = response.json()
        return isinstance(data, dict) and data.get("ready") is True and data.get("running") is True
    except (httpx.HTTPError, OSError, ValueError, KeyError):
        return False
