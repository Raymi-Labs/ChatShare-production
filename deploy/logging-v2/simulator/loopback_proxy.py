#!/usr/bin/env python3
"""Logging v2 simulator: a loopback-only HTTP proxy that forwards ONLY to the
local fake upstream. The simulated control's egress URL points here, so the
sellable-account checks (which require an active egress) pass without any
real proxy or network egress.

Any request whose target is not 127.0.0.1:<allowed port> is refused with 403.

    python3 -I loopback_proxy.py --port 18953 --allow 127.0.0.1:18950
"""
import argparse
import asyncio


async def pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        writer.close()


def handler(allowed):
    async def handle(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        first = head.split(b"\r\n", 1)[0].decode("latin-1").split()
        method, target = (first + ["", ""])[:2]
        host_port = target if method == "CONNECT" else target.split("//", 1)[-1].split("/", 1)[0]
        if host_port != allowed:
            writer.write(b"HTTP/1.1 403 Forbidden\r\ncontent-length: 0\r\n\r\n")
            await writer.drain()
            writer.close()
            return
        host, port = allowed.rsplit(":", 1)
        up_r, up_w = await asyncio.open_connection(host, int(port))
        if method == "CONNECT":
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
        else:
            # Plain-HTTP proxy requests use the absolute form ("GET http://h:p/x");
            # origin servers expect the origin form ("GET /x").
            line, rest = head.split(b"\r\n", 1)
            m, t, v = line.split(b" ", 2)
            path = b"/" + t.split(b"//", 1)[-1].split(b"/", 1)[1] if b"/" in t.split(b"//", 1)[-1] else b"/"
            up_w.write(m + b" " + path + b" " + v + b"\r\n" + rest)
            await up_w.drain()
        await asyncio.gather(pipe(reader, up_w), pipe(up_r, writer))
    return handle


async def main(port, allowed):
    server = await asyncio.start_server(handler(allowed), "127.0.0.1", port)
    print(f'{{"event":"loopback_proxy_listening","addr":"127.0.0.1:{port}","only":"{allowed}"}}', flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=18953)
    p.add_argument("--allow", default="127.0.0.1:18950")
    a = p.parse_args()
    asyncio.run(main(a.port, a.allow))
