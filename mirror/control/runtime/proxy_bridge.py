"""Loopback-only SOCKS5 bridge. Authenticated upstream, remote DNS, no logs."""

import asyncio
import ipaddress


def local_noauth(upstream):
    return (upstream.get("allow_loopback_noauth") is True
            and upstream.get("host") in ("127.0.0.1", "::1")
            and not upstream.get("username") and not upstream.get("password"))


def noauth(upstream):
    return local_noauth(upstream) or (upstream.get('allow_public_noauth') is True and not upstream.get('username') and not upstream.get('password') and ipaddress.ip_address(upstream['host']).is_global)


async def address(reader):
    kind = (await reader.readexactly(1))[0]
    if kind == 1:
        raw = await reader.readexactly(4)
    elif kind == 4:
        raw = await reader.readexactly(16)
    elif kind == 3:
        size = await reader.readexactly(1)
        raw = size + await reader.readexactly(size[0])
    else:
        raise ValueError("invalid_address")
    return bytes([kind]) + raw


async def connect(upstream, target):
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(upstream["host"], int(upstream["port"])), 10
    )
    try:
        if noauth(upstream):
            writer.write(b"\x05\x01\x00")
            await writer.drain()
            if await reader.readexactly(2) != b"\x05\x00":
                raise ValueError("loopback_proxy_negotiation_failed")
        else:
            username = upstream.get("username", "").encode()
            password = upstream.get("password", "").encode()
            if not 1 <= len(username) <= 255 or not 1 <= len(password) <= 255:
                raise ValueError("proxy_auth_invalid")
            writer.write(b"\x05\x01\x02")
            await writer.drain()
            if await reader.readexactly(2) != b"\x05\x02":
                raise ValueError("proxy_auth_required")
            writer.write(b"\x01" + bytes([len(username)]) + username
                         + bytes([len(password)]) + password)
            await writer.drain()
            if await reader.readexactly(2) != b"\x01\x00":
                raise ValueError("proxy_auth_failed")
        writer.write(b"\x05\x01\x00" + target)
        await writer.drain()
        if await reader.readexactly(3) != b"\x05\x00\x00":
            raise ValueError("proxy_connect_failed")
        await address(reader)
        await reader.readexactly(2)
        return reader, writer
    except BaseException:
        writer.close()
        await writer.wait_closed()
        raise


async def relay(reader, writer):
    while chunk := await reader.read(65536):
        writer.write(chunk)
        await writer.drain()


async def serve_client(reader, writer, upstream):
    remote = None
    try:
        async with asyncio.timeout(20):
            version, count = await reader.readexactly(2)
            if version != 5 or 0 not in await reader.readexactly(count):
                raise ValueError("socks_required")
            writer.write(b"\x05\x00")
            await writer.drain()
            if await reader.readexactly(3) != b"\x05\x01\x00":
                raise ValueError("connect_only")
            target = await address(reader) + await reader.readexactly(2)
            rr, remote = await connect(upstream, target)
            writer.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            await writer.drain()
        tasks = [
            asyncio.create_task(relay(reader, remote)),
            asyncio.create_task(relay(rr, writer)),
        ]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    except Exception:
        pass  # No upstream authentication material in errors.
    finally:
        if remote:
            remote.close()
        writer.close()
        await writer.wait_closed()


async def start(upstream, port):
    if not noauth(upstream) and (not upstream.get("username") or not upstream.get("password")):
        raise ValueError("authenticated_proxy_required")
    return await asyncio.start_server(
        lambda r, w: serve_client(r, w, upstream), "127.0.0.1", port
    )
