#!/usr/bin/env python3
"""Logging v2 step 6: drive acceptance as the seeded test user and record numbers.

Reads the test user's password from the acceptance seed file over SSH (never
printed). Does: session -> login -> /app -> /orders -> /api/orders (attempt) ->
logout, and prints one JSON line per step with status and X-Request-ID only.
"""
import http.cookiejar
import json
import subprocess
import sys
import urllib.error
import urllib.request

BASE = "https://site.acceptance.chat.chatshare.tv"
SEED = "/opt/chatshare-commercial-staging/e9b6d0161f931b0bec84667be7790ee8276051c1/business-state/logging-v2-acceptance-user.json"
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=12",
       "-i", "/Users/Zhuanz/.ssh/id_ed25519", "ubuntu@15.204.47.100"]


def seed():
    out = subprocess.run(SSH + [f"sudo -n cat {SEED}"], capture_output=True, text=True, timeout=30, check=True).stdout
    return json.loads(out)


jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def call(step, method, path, payload=None, csrf="", accept="application/json"):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Accept", accept)
    if data is not None:
        req.add_header("Content-Type", "application/json")
        req.add_header("Origin", BASE)
    if csrf:
        req.add_header("x-csrf-token", csrf)
    try:
        with opener.open(req, timeout=30) as r:
            status, headers, body = r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        status, headers, body = e.code, e.headers, e.read()
    row = {"step": step, "method": method, "path": path, "status": status, "request_id": headers.get("x-request-id", "")}
    print(json.dumps(row), flush=True)
    try:
        return json.loads(body)
    except ValueError:
        return {}


def main():
    s = seed()
    session = call("session", "GET", "/api/session")
    login = call("login", "POST", "/api/auth/login", {"email": s["email"], "password": s["password"]}, session.get("csrf_token", ""))
    del s
    session = call("session-after-login", "GET", "/api/session")
    csrf = session.get("csrf_token", "")
    call("dashboard", "GET", "/app", accept="text/html")
    call("orders-page", "GET", "/orders", accept="text/html")
    call("order-attempt", "POST", "/api/orders", {"product_id": "plus-shared_5-day", "request_key": "logging-v2-step6-order-1"}, csrf)
    call("missing-page", "GET", "/orders/does-not-exist", accept="text/html")
    call("logout", "POST", "/api/auth/logout", {}, csrf)
    return 0


if __name__ == "__main__":
    sys.exit(main())
