#!/usr/bin/env python3
"""Logging v2 simulator: run the mirror test suite's FakeUpstream on a fixed
loopback port, and print one JSON line per request it receives (method, path,
and the request number it saw — which proves whether the mirror stripped our
internal headers before calling "upstream").

Binds 127.0.0.1 only. Never talks to any third party.
"""
import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_upstream import FakeUpstream  # noqa: E402

INTERNAL = ("x-request-id", "traceparent", "tracestate", "x-cs-trace", "x-cs-hop")


class LoggingFakeUpstream(FakeUpstream):
    async def _handle(self, reader, writer):
        before = len(self.seen)
        await super()._handle(reader, writer)
        for s in self.seen[before:]:
            headers = {k.lower(): v for k, v in (s.headers or {}).items()}
            print(json.dumps({"service": "fake-upstream", "layer": "upstream", "kind": "request",
                              "method": s.method, "route": s.target.split("?", 1)[0][:120],
                              "leaked_internal_headers": sorted(k for k in INTERNAL if k in headers)}),
                  flush=True)


async def main(port: int) -> None:
    upstream = LoggingFakeUpstream()
    upstream._server = await asyncio.start_server(upstream._handle, "127.0.0.1", port)
    upstream.port = port
    print(f'{{"event":"fake_upstream_listening","addr":"127.0.0.1:{port}"}}', flush=True)
    async with upstream._server:
        await upstream._server.serve_forever()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=18950)
    asyncio.run(main(p.parse_args().port))
