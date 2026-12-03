"""Live smoke: boot the mirror against the real upstream and ask it for the page.

Deliberately a handful of requests rather than a page load. Every request spends
upstream trust, and a clean egress is the scarce resource here — the sweep is
what turns a healthy account into a challenged one. Full-fidelity acceptance is
a browser walking the real page, not this.

Usage:  .venv/bin/python smoke.py
"""
from __future__ import annotations

import asyncio
import contextlib
import time

import uvicorn
from curl_cffi.requests import AsyncSession

from mirror import seats
from mirror.app import create_app
from mirror.config import load_settings
from mirror.upstream import Gate

# Close to what a real navigation carries. A thin header set is itself a signal,
# and the point of the smoke is to see what the account actually gets.
BROWSER_HEADERS = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "accept-language": "en-US,en;q=0.9",
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "sec-fetch-site": "none",
    "upgrade-insecure-requests": "1",
}


@contextlib.asynccontextmanager
async def serving(app):
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


def describe(name: str, response) -> None:
    body = response.text
    leaked = "chatgpt.com" in body or "chat.openai.com" in body
    has_session = '"session"' in body or '"accessToken"' in body
    print(f"  {name:<28} HTTP {response.status_code}  {len(body):>7} B"
          f"  leaked_official_host={leaked}  has_session_marker={has_session}")
    mitigations = response.headers.get("cf-mitigated")
    if mitigations:
        print(f"      cf-mitigated: {mitigations}")


async def main() -> None:
    settings = load_settings()
    print(f"upstream : {settings.upstream_origin}")
    print(f"egress   : {settings.proxy or 'direct (no proxy)'}")
    print(f"cookies  : {len(settings.cookies)} in the bundle")
    print()

    gate = Gate(settings)
    # As the owner: nothing is served without a seat pass. Minted in-process
    # with the key the app signs with, never printed.
    owner, _ = seats.issue_pass(seats.pass_key(settings.carpool_key), seats.OWNER,
                                time.time() + 600)
    async with serving(create_app(gate)) as base, \
            AsyncSession(headers={"Cookie": f"{seats.COOKIE}={owner}"}) as client:
        for name, path in (("main page", "/"),
                           ("auth session", "/api/auth/session"),
                           ("identity", "/backend-api/me")):
            response = await client.get(f"{base}{path}", headers=BROWSER_HEADERS, timeout=60)
            describe(name, response)

    await gate.aclose()


if __name__ == "__main__":
    asyncio.run(main())
