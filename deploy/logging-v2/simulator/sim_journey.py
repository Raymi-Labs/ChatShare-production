#!/usr/bin/env python3
"""Logging v2 simulator journey, run ON OVH against loopback ports only.

Plays the business site against the simulated control's /v1 API with ONE
request number, then enters the simulated mirror with the ticket and sends one
chat message, which the simulated mirror forwards to the local fake upstream.

  reserve -> activate -> entry ticket -> GET /enter (mirror) -> POST /backend-api/f/conversation

Every call carries the same X-Request-ID/traceparent as the edge would send
(the control trusts the integration client; the mirror trusts the edge flag),
so all hops log the same number. Prints one JSON line per step: status + number.
Reads the client secret from the sim env file; never prints it.
"""
import http.cookiejar
import json
import secrets
import sys
import urllib.error
import urllib.request
from urllib.parse import urlsplit

CONTROL = "http://127.0.0.1:18952"
MIRROR = "http://127.0.0.1:18951"
ENV = sys.argv[1] if len(sys.argv) > 1 else "/opt/logging-v2-acceptance/sim/sim.env"

env = dict(line.strip().split("=", 1) for line in open(ENV) if "=" in line and not line.startswith("#"))
clients = json.loads(env["MIRROR_CLIENTS_JSON"])
cid, cfg = next(iter(clients.items()))
RID = secrets.token_hex(16)


def hdrs(extra=None, edge=False):
    h = {"x-request-id": RID, "traceparent": f"00-{RID}-{secrets.token_hex(8)}-01", "accept": "application/json"}
    if edge:
        h["x-cs-edge-trusted"] = "1"
    h.update(extra or {})
    return h


jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), urllib.request.HTTPRedirectHandler())
opener.handlers = [h for h in opener.handlers if not isinstance(h, urllib.request.HTTPRedirectHandler)]


def call(step, method, url, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if data is not None:
        req.add_header("content-type", "application/json")
    try:
        with opener.open(req, timeout=30) as r:
            status, h, raw = r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        status, h, raw = e.code, e.headers, e.read()
    print(json.dumps({"step": step, "status": status, "request_id": h.get("x-request-id", ""),
                      "same_number": h.get("x-request-id", "") == RID}), flush=True)
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw


auth = {"x-mirror-client": cid, "authorization": "Bearer " + cfg["secret"]}
print(json.dumps({"request_id": RID}), flush=True)
st, r = call("reserve", "POST", CONTROL + "/v1/reservations", dict(
    # One simulated business user per run: a user with an active grant may not reserve again.
    subject_ref="logging-v2-sim-user-" + RID[:8], tier="plus", pool_policy="shared_5", duration_seconds=86400,
    request_key="lv2-sim-" + RID[:12]), hdrs(auth))
if st != 200:
    sys.exit("reserve failed")
st, g = call("activate", "POST", CONTROL + f"/v1/reservations/{r['reservation_id']}/activate",
             dict(request_key="lv2-sim-act-" + RID[:12]), hdrs(auth))
st, e = call("entry", "POST", CONTROL + f"/v1/grants/{g['grant_id']}/entry", None, hdrs(auth))
ticket = urlsplit(e["entry_url"]).query
st, _ = call("mirror-enter", "GET", MIRROR + "/enter?" + ticket,
             None, hdrs({"accept": "text/html", "host": "sim.acceptance.chat.chatshare.tv"}, edge=True))
# The seat cookie is Secure (the public origin is HTTPS); on this loopback HTTP
# hop the cookie jar will not resend it, so forward it explicitly.
seat_cookie = "; ".join(f"{c.name}={c.value}" for c in jar)
# Load the chat page like a browser: it carries the per-document binding the
# page script then sends on every write (x-chatshare-binding).
st, page = call("mirror-page", "GET", MIRROR + "/", None,
                hdrs({"accept": "text/html", "sec-fetch-mode": "navigate",
                      "host": "sim.acceptance.chat.chatshare.tv", "cookie": seat_cookie}, edge=True))
import re as _re

m = _re.search(rb'data-binding="([0-9a-f]{32})"', page if isinstance(page, (bytes, bytearray)) else b"")
binding = m.group(1).decode() if m else ""
print(json.dumps({"step": "binding-found", "ok": bool(binding)}), flush=True)
st, body = call("mirror-send", "POST", MIRROR + "/backend-api/f/conversation",
                {"action": "next", "messages": [], "parent_message_id": "client-created-root"},
                hdrs({"accept": "text/event-stream", "host": "sim.acceptance.chat.chatshare.tv",
                      "cookie": seat_cookie, "x-chatshare-binding": binding}, edge=True))
done = isinstance(body, (bytes, bytearray)) and b"[DONE]" in body
print(json.dumps({"step": "stream", "completed": done}), flush=True)
