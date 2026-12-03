"""Exercise runtime boundaries locally; never launch Chrome, Xvfb or a VM."""

import asyncio
import importlib.util
import time
from pathlib import Path

import pytest


@pytest.fixture
def runtime_module(monkeypatch):
    root = Path(__file__).resolve().parents[2] / "deploy" / "linux-chrome"
    monkeypatch.syspath_prepend(str(root))
    spec = importlib.util.spec_from_file_location("linux_chrome_runtime", root / "service.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def runtime(runtime_module, tmp_path):
    instance = runtime_module.Runtime({"profiles_dir": str(tmp_path / "profiles")})
    instance.current = {
        "request_id": "request-one", "profile_id": "profile-one", "slot_id": "slot-one",
        "expires_at": int(time.time()) + 60, "cdp_port": 9223,
        "major": 150, "timezone": "America/New_York", "capturing": False,
    }
    from types import SimpleNamespace
    instance.processes = [SimpleNamespace(poll=lambda: None) for _ in range(4)]
    yield instance
    instance.instance_lock.close()


async def test_runtime_retry_cannot_open_a_different_profile(runtime):
    same = {"request_id": "request-one", "profile_id": "profile-one", "slot_id": "slot-one"}
    assert await runtime.open(same) is runtime.current
    for change in ({"profile_id": "profile-two"}, {"slot_id": "slot-two"}, {"request_id": "request-two"}):
        with pytest.raises(ValueError, match="profile_busy"):
            await runtime.open({**same, **change})


async def test_capture_timeout_releases_runtime_for_retry(runtime, runtime_module, monkeypatch):
    async def stuck(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(runtime_module, "capture", stuck)
    monkeypatch.setattr(runtime_module, "CAPTURE_TIMEOUT", 0.01, raising=False)
    task = asyncio.create_task(runtime.export())
    try:
        await asyncio.sleep(0.05)
        assert task.done(), "capture must end before the worker HTTP timeout"
        with pytest.raises(TimeoutError):
            await task
        assert runtime.current["capturing"] is False
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_bridge_preserves_remote_dns_and_requires_upstream_auth(runtime_module):
    import proxy_bridge

    received = []

    async def socks(reader, writer):
        try:
            assert await reader.readexactly(3) == b"\x05\x01\x02"
            writer.write(b"\x05\x02")
            await writer.drain()
            assert await reader.readexactly(1) == b"\x01"
            name = await reader.readexactly((await reader.readexactly(1))[0])
            password = await reader.readexactly((await reader.readexactly(1))[0])
            received.append((name, password))
            writer.write(b"\x01\x00")
            await writer.drain()
            assert await reader.readexactly(3) == b"\x05\x01\x00"
            received.append(await proxy_bridge.address(reader) + await reader.readexactly(2))
            writer.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            await writer.drain()
            while chunk := await reader.read(1024):
                writer.write(chunk)
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    upstream = await asyncio.start_server(socks, "127.0.0.1", 0)
    bridge = await proxy_bridge.start({
        "host": "127.0.0.1", "port": upstream.sockets[0].getsockname()[1],
        "username": "fixture-user", "password": "fixture-auth",
    }, 0)
    writer = None
    try:
        async with asyncio.timeout(3):
            reader, writer = await asyncio.open_connection("127.0.0.1", bridge.sockets[0].getsockname()[1])
            writer.write(b"\x05\x01\x00")
            await writer.drain()
            assert await reader.readexactly(2) == b"\x05\x00"
            target = b"\x03\x0bchatgpt.com\x01\xbb"
            writer.write(b"\x05\x01\x00" + target)
            await writer.drain()
            assert (await reader.readexactly(10))[:2] == b"\x05\x00"
            writer.write(b"transport-fixture")
            await writer.drain()
            assert await reader.readexactly(17) == b"transport-fixture"
            assert received == [(b"fixture-user", b"fixture-auth"), target]
    finally:
        if writer:
            writer.close()
            await writer.wait_closed()
        bridge.close()
        upstream.close()
        await bridge.wait_closed()
        await upstream.wait_closed()


async def test_queued_expiry_rechecks_replacement_under_lock(runtime):
    async with runtime.lock:
        runtime.current["expires_at"] = 0
        task = asyncio.create_task(runtime.maintain())
        await asyncio.sleep(0)
        assert not task.done()
        replacement = {**runtime.current, "session_id": "new", "expires_at": time.time() + 60}
        runtime.current = replacement
    await task
    assert runtime.current is replacement
    runtime.processes = []
    runtime.current["expires_at"] = 0
    await runtime.maintain()
    assert runtime.current is None


@pytest.mark.parametrize("dead", range(4))
async def test_dead_child_releases_session_and_all_resources(runtime, runtime_module, monkeypatch, dead):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    class Process:
        def __init__(self): self.code = None
        def poll(self): return self.code
        def terminate(self): self.code = 0
        def wait(self): return self.code
    processes = [Process() for _ in range(4)]
    processes[dead].code = 1
    runtime.processes = processes
    client = SimpleNamespace(close=AsyncMock())
    # Real close path is exercised, including the live sibling children.
    runtime.clients = [client]
    await runtime.maintain()
    assert runtime.current is None and runtime.processes == []
    assert all(p.poll() is not None for p in processes)
    client.close.assert_awaited_once()
    # Exercise the real open path with synthetic process/HTTP boundaries only.
    runtime.cfg.update(chrome_version='150.0.0.0', slots={
        'slot-one': {'timezone':'America/New_York', 'upstream':{}}})
    monkeypatch.setattr(runtime_module.subprocess, 'run',
                        lambda *a, **kw: SimpleNamespace(stdout='Google Chrome 150.0.0.0'))
    bridge = SimpleNamespace(close=lambda: None, wait_closed=AsyncMock())
    monkeypatch.setattr(runtime_module, 'start_bridge', AsyncMock(return_value=bridge))
    monkeypatch.setattr(runtime, 'spawn', lambda *a, **kw: runtime.processes.append(Process()))
    monkeypatch.setattr(runtime_module.asyncio, 'sleep', AsyncMock())
    import httpx
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: real_client(
        **kw, transport=httpx.MockTransport(lambda request: httpx.Response(200))))
    opened = await runtime.open({'profile_id':'profile-one','slot_id':'slot-one',
        'request_id':'request-new','timezone':'America/New_York','expires_at':int(time.time())+60})
    assert opened['request_id'] == 'request-new' and runtime.usable()
    await runtime.close()


def test_five_instance_ports_profiles_and_bridge_allowlist(runtime_module, tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / 'deploy/linux-chrome'))
    import instances
    configs = instances.configurations('150.0.0.0')
    assert len(configs) == 5
    for key in ('port','cdp_port','vnc_port','websockify_port','bridge_port','display','profiles_dir'):
        assert len({c[key] for c in configs.values()}) == 5
    assert all(list(c['slots']) == [vm] for vm, c in configs.items())
    monkeypatch.syspath_prepend(str(root / 'carpool/deploy/chatshare-slot-worker'))
    import host_relay
    assert host_relay.PORTS == (8787,8793,8794,8795,8796,8797)
    for bind, subnet in [('0.0.0.0','0.0.0.0/0'),('8.8.8.8','8.8.8.0/24'),('172.31.0.1','172.30.0.0/24')]:
        with pytest.raises(ValueError):
            host_relay.validate(bind, subnet)
    assert str(host_relay.validate('172.30.0.1','172.30.0.0/24')) == '172.30.0.0/24'


async def test_auth_socks_protocol_without_listening_socket(runtime_module, monkeypatch):
    import proxy_bridge
    incoming = asyncio.StreamReader()
    incoming.feed_data(b'\x05\x02\x01\x00\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x50')
    incoming.feed_eof()
    class Writer:
        def __init__(self): self.data = bytearray()
        def write(self, data): self.data.extend(data)
        async def drain(self): pass
        def close(self): pass
        async def wait_closed(self): pass
    writer = Writer()
    async def connect(host, port):
        assert (host, port) == ('proxy.test',1080)
        return incoming, writer
    monkeypatch.setattr(proxy_bridge.asyncio, 'open_connection', connect)
    destination = b'\x03\x0bchatgpt.com\x01\xbb'
    _, actual = await proxy_bridge.connect({'host':'proxy.test','port':1080,'username':'u','password':'p'}, destination)
    assert actual is writer
    assert bytes(writer.data) == b'\x05\x01\x02\x01\x01u\x01p\x05\x01\x00' + destination


async def test_runtime_proxy_mismatch_rejects_before_processes(runtime_module, tmp_path):
    runtime = runtime_module.Runtime({'profiles_dir':str(tmp_path/'isolated'), 'slots':{'vm-one':{'timezone':'UTC','proxy_id':'proxy-one'}}})
    try:
        with pytest.raises(ValueError, match='proxy_route_mismatch'):
            await runtime.open({'profile_id':'profile-one','slot_id':'vm-one','timezone':'UTC','proxy_id':'wrong'})
        with pytest.raises(ValueError, match='proxy_route_invalid'):
            await runtime.open({'profile_id':'profile-one','slot_id':'vm-one','timezone':'UTC','proxy_id':'proxy-one','proxy_url':'http://direct.test'})
        assert runtime.current is None and not runtime.processes
    finally:
        runtime.instance_lock.close()


async def test_runtime_receives_same_authenticated_proxy_as_mirror(runtime_module, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    runtime = runtime_module.Runtime({'profiles_dir':str(tmp_path/'vm-one'), 'chrome_version':'150.0.0.0',
        'slots':{'vm-one':{'timezone':'UTC','proxy_id':'proxy-one'}}})
    class Process:
        def __init__(self): self.code=None
        def poll(self): return self.code
        def terminate(self): self.code=0
        def wait(self): return self.code
    bridge = SimpleNamespace(close=lambda:None,wait_closed=AsyncMock())
    start = AsyncMock(return_value=bridge)
    monkeypatch.setattr(runtime_module,'start_bridge',start)
    monkeypatch.setattr(runtime_module.subprocess,'run',lambda *a,**kw:SimpleNamespace(stdout='Google Chrome 150.0.0.0'))
    monkeypatch.setattr(runtime,'spawn',lambda *a,**kw:runtime.processes.append(Process()))
    monkeypatch.setattr(runtime_module.asyncio,'sleep',AsyncMock())
    import httpx
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx,'AsyncClient',lambda **kw:original(**kw,transport=httpx.MockTransport(lambda request:httpx.Response(200))))
    try:
        await runtime.open({'profile_id':'plus-01','slot_id':'vm-one','timezone':'UTC','proxy_id':'proxy-one',
            'proxy_url':'socks5h://synthetic:encoded%40fixture@proxy.test:1080','expires_at':int(time.time())+900})
        start.assert_awaited_once_with({'host':'proxy.test','port':1080,'username':'synthetic','password':'encoded@fixture'},11090)
        assert runtime.usable()
    finally:
        await runtime.close()
        runtime.instance_lock.close()
