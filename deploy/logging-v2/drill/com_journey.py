#!/usr/bin/env python3
"""M5 drill (commercial): one synthetic user journey on the drill site, loopback only.

  GET /api/session -> POST /api/auth/login -> GET /app -> POST /api/orders (plus-shared_5-day)
  -> POST /api/auth/logout

Logged-in actions write audit rows on v2 (login.succeeded, order.created, logout).
The drill user is created by com_seed_user.py inside the site container; its password
lives only in the drill state dir (0600) and is passed in via --env-file, never printed.
Prints status + request-id-present per step.
"""
import http.client
import json
import os

ADDR = ("127.0.0.1", 8920)
HOST = "site.lv2drill.invalid"
ORIGIN = "https://" + HOST
jar = {}


def call(step, method, path, body=None, csrf="", accept="application/json"):
    c = http.client.HTTPConnection(*ADDR, timeout=30)
    h = {"host": HOST, "accept": accept}
    if jar:
        h["cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h.update({"content-type": "application/json", "origin": ORIGIN})
    if csrf:
        h["x-csrf-token"] = csrf
    c.request(method, path, body=data, headers=h)
    r = c.getresponse()
    raw = r.read()
    for sc in r.msg.get_all("set-cookie") or []:
        k, _, rest = sc.partition("=")
        jar[k.strip()] = rest.split(";", 1)[0]
    print(json.dumps({"step": step, "status": r.status, "request_id": bool(r.getheader("x-request-id"))}), flush=True)
    c.close()
    try:
        return r.status, json.loads(raw)
    except ValueError:
        return r.status, {}


st, s = call("session", "GET", "/api/session")
st, _ = call("login", "POST", "/api/auth/login", {"email": os.environ["DRILL_EMAIL"], "password": os.environ["DRILL_PASSWORD"]},
             s.get("csrf_token", ""))
st, s = call("session-after-login", "GET", "/api/session")
csrf = s.get("csrf_token", "")
call("dashboard", "GET", "/app", accept="text/html")
import secrets  # noqa: E402

st, order = call("order", "POST", "/api/orders",
                 {"product_id": "plus-shared_5-day", "request_key": "lv2drill-" + secrets.token_hex(8)}, csrf)
call("logout", "POST", "/api/auth/logout", {}, csrf)
