#!/usr/bin/env python3
"""One full public-benefit chat round trip on the isolated stack (loopback only).

  site: POST /identity -> POST /enter/plus (ticket) ->
  mirror: GET /enter?t= (seat pass) -> GET / (document, data-binding) ->
          POST /backend-api/f/conversation with x-chatshare-binding -> [DONE]

All traffic stays on 127.0.0.1. The site and mirror use the isolated
`*.lv2drill.invalid` origins; Host/Origin headers carry those names so origin
checks run exactly as in production. Prints one JSON line per step.
"""
import http.client
import json
import re
import sys
from urllib.parse import urlsplit

SITE = ("127.0.0.1", 18971)
MIRROR = ("127.0.0.1", 18972)
SITE_ORIGIN = "https://site.lv2drill.invalid"
MIRROR_HOST = "mirror.lv2drill.invalid"
results = {}


def request(addr, method, path, host, headers=None, body=None):
    conn = http.client.HTTPConnection(*addr, timeout=60)
    h = {"host": host}
    h.update(headers or {})
    data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
    if isinstance(body, (dict, list)):
        h["content-type"] = "application/json"
    conn.request(method, path, body=data, headers=h)
    r = conn.getresponse()
    raw = r.read()
    out = (r.status, {k.lower(): v for k, v in r.getheaders()}, raw, r.msg.get_all("set-cookie") or [])
    conn.close()
    return out


def cookie_value(set_cookies, name):
    for sc in set_cookies:
        k, _, rest = sc.partition("=")
        if k.strip() == name:
            return rest.split(";", 1)[0]
    return ""


def step(name, ok, **extra):
    results[name] = bool(ok)
    print(json.dumps({"step": name, "ok": bool(ok), **extra}), flush=True)
    if not ok:
        print(json.dumps({"round_trip": False, "failed_at": name}), flush=True)
        sys.exit(1)


st, h, _, sc = request(SITE, "POST", "/identity", "site.lv2drill.invalid", {"origin": SITE_ORIGIN})
visitor = cookie_value(sc, [c.split("=", 1)[0] for c in sc][0] if sc else "")
step("site-identity", st == 204 and visitor, status=st)
vname = sc[0].split("=", 1)[0]

st, h, _, _ = request(SITE, "POST", "/enter/plus", "site.lv2drill.invalid",
                      {"origin": SITE_ORIGIN, "cookie": f"{vname}={visitor}"})
loc = h.get("location", "")
ticket_ok = st == 303 and loc.startswith("https://" + MIRROR_HOST + "/enter?t=")
step("site-enter-ticket", ticket_ok, status=st, redirect_host=urlsplit(loc).hostname)

path = loc.split(MIRROR_HOST, 1)[1]
st, h, _, sc = request(MIRROR, "GET", path, MIRROR_HOST, {"accept": "text/html"})
pass_cookie = [c.split(";", 1)[0] for c in sc]
step("mirror-enter", st in (200, 302, 303) and pass_cookie, status=st, cookies=len(pass_cookie))
jar = "; ".join(pass_cookie)

st, h, page, _ = request(MIRROR, "GET", "/", MIRROR_HOST,
                         {"accept": "text/html", "sec-fetch-mode": "navigate", "sec-fetch-dest": "document",
                          "cookie": jar})
m = re.search(rb'data-binding="([0-9a-f]{32})"', page)
step("mirror-document", st == 200 and m, status=st, bytes=len(page))
binding = m.group(1).decode()

st, h, body, _ = request(MIRROR, "POST", "/backend-api/f/conversation", MIRROR_HOST,
                         {"accept": "text/event-stream", "cookie": jar, "x-chatshare-binding": binding,
                          "origin": "https://" + MIRROR_HOST, "sec-fetch-dest": "empty"},
                         {"action": "next", "messages": [{"id": "m1", "author": {"role": "user"},
                          "content": {"content_type": "text", "parts": ["hello"]}}],
                          "parent_message_id": "client-created-root", "model": "auto"})
step("mirror-send", st == 200 and b"[DONE]" in body, status=st, bytes=len(body),
     request_id=h.get("x-request-id", ""))
# Drill only: give the seat back the way the page's release button does, so repeated journeys
# never exhaust the synthetic account's 3 seats. A seat with a running task is (correctly) kept;
# pub_finish_tasks.py finishes the drill's tasks first (the fake upstream never sends the
# turn-complete signal the mirror waits for).
st, h, page, _ = request(SITE, "GET", "/", "site.lv2drill.invalid", {"cookie": f"{vname}={visitor}", "accept": "text/html"})
leases = sorted(set(re.findall(rb'/release/([A-Za-z0-9_-]{8,})', page)))
print(json.dumps({"step": "seat-held", "leases": len(leases)}), flush=True)
print(json.dumps({"round_trip": all(results.values())}), flush=True)
