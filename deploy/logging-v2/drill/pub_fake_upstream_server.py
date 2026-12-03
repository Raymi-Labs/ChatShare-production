#!/usr/bin/env python3
"""Public mirror-mvp FakeUpstream on a fixed loopback port; one JSON line per
request with the internal request-number headers it received (must be none)."""
import argparse
import asyncio
import json
import sys

sys.path.insert(0, "/upstream")
from fake_upstream import FakeUpstream  # noqa: E402

INTERNAL = ("x-request-id", "traceparent", "tracestate", "x-cs-trace", "x-cs-hop", "x-carpool-key")


class LoggingFakeUpstream(FakeUpstream):
    async def _handle(self, reader, writer):
        before = len(self.seen)
        await super()._handle(reader, writer)
        for s in self.seen[before:]:
            headers = {k.lower(): v for k, v in (s.headers or {}).items()}
            print(json.dumps({"service": "fake-upstream", "method": s.method,
                              "route": s.target.split("?", 1)[0][:120],
                              "leaked_internal_headers": sorted(k for k in INTERNAL if k in headers)}),
                  flush=True)


async def main(port, big_page):
    up = LoggingFakeUpstream()
    if big_page:
        # A synthetic chat document of production size (p50 0.70 MB), full of
        # official-host URLs so the mirror's rewrite does real work on it.
        import random
        rng = random.Random(7)
        parts, n = [], 0
        while n < 700_000:
            s = ('<a href="https://chatgpt.com/c/%08x">对话 %d 示例</a>'
                 '<script src="https://cdn.oaistatic.com/assets/%08x.js"></script>'
                 % (rng.randrange(1 << 32), n, rng.randrange(1 << 32)))
            parts.append(s)
            n += len(s.encode())
        body = ('<!doctype html><html><head><meta charset="utf-8"></head><body>'
                + "".join(parts) + "</body></html>").encode()
        up.pages["/"] = ("text/html; charset=utf-8", body)
        print(json.dumps({"event": "big_page", "bytes": len(body)}), flush=True)
    up._server = await asyncio.start_server(up._handle, "127.0.0.1", port)
    up.port = port
    print(json.dumps({"event": "fake_upstream_listening", "port": port}), flush=True)
    async with up._server:
        await up._server.serve_forever()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=18960)
    p.add_argument("--big-page", action="store_true")
    a = p.parse_args()
    asyncio.run(main(a.port, a.big_page))
