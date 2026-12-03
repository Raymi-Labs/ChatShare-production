#!/usr/bin/env python3
"""Local no-auth SOCKS5 -> authenticated SOCKS5 relay.

Chrome 150 rejects socks5://user:pass@host — this relay strips auth at the
system level so Chrome only sees socks5://127.0.0.1:<local_port>.

Usage: python3 socks5_relay.py <local_port> <upstream_host> <upstream_port> <user> <password>
"""
import asyncio
import struct
import sys

SOCKS5_VERSION = 5


async def socks5_connect(upstream_host, upstream_port, user, password, dst_host, dst_port):
    r, w = await asyncio.open_connection(upstream_host, upstream_port)
    w.write(bytes([SOCKS5_VERSION, 1, 2]))
    await w.drain()
    resp = await r.readexactly(2)
    if resp[1] != 2:
        raise ConnectionError(f'upstream wants auth method {resp[1]}')
    u, p = user.encode(), password.encode()
    w.write(bytes([1, len(u)]) + u + bytes([len(p)]) + p)
    await w.drain()
    resp = await r.readexactly(2)
    if resp[1] != 0:
        raise ConnectionError('upstream auth failed')
    host_b = dst_host.encode()
    w.write(bytes([SOCKS5_VERSION, 1, 0, 3, len(host_b)]) + host_b + struct.pack('!H', dst_port))
    await w.drain()
    hdr = await r.readexactly(4)
    if hdr[1] != 0:
        raise ConnectionError(f'upstream CONNECT failed: {hdr[1]}')
    atype = hdr[3]
    if atype == 1:
        await r.readexactly(6)
    elif atype == 3:
        n = (await r.readexactly(1))[0]
        await r.readexactly(n + 2)
    elif atype == 4:
        await r.readexactly(18)
    return r, w


async def handle(client_r, client_w, upstream_host, upstream_port, user, password):
    try:
        hdr = await client_r.readexactly(2)
        nmethods = hdr[1]
        await client_r.readexactly(nmethods)
        client_w.write(bytes([SOCKS5_VERSION, 0]))
        await client_w.drain()
        req = await client_r.readexactly(4)
        atype = req[3]
        if atype == 3:
            n = (await client_r.readexactly(1))[0]
            dst_host = (await client_r.readexactly(n)).decode()
        elif atype == 1:
            dst_host = '.'.join(str(b) for b in await client_r.readexactly(4))
        else:
            raise ValueError(f'unsupported atype {atype}')
        dst_port = struct.unpack('!H', await client_r.readexactly(2))[0]
        up_r, up_w = await socks5_connect(upstream_host, upstream_port, user, password, dst_host, dst_port)
        client_w.write(bytes([SOCKS5_VERSION, 0, 0, 1, 0, 0, 0, 0, 0, 0]))
        await client_w.drain()

        async def pipe(src, dst):
            try:
                while True:
                    data = await src.read(65536)
                    if not data:
                        break
                    dst.write(data)
                    await dst.drain()
            except Exception:  # noqa: BLE001
                pass
            finally:
                try:
                    dst.close()
                except Exception:  # noqa: BLE001
                    pass

        await asyncio.gather(pipe(client_r, up_w), pipe(up_r, client_w))
    except Exception:  # noqa: BLE001
        pass
    finally:
        client_w.close()


async def main():
    local_port = int(sys.argv[1])
    up_host, up_port = sys.argv[2], int(sys.argv[3])
    user, password = sys.argv[4], sys.argv[5]
    server = await asyncio.start_server(
        lambda r, w: handle(r, w, up_host, up_port, user, password),
        '127.0.0.1', local_port,
    )
    async with server:
        await server.serve_forever()


asyncio.run(main())
