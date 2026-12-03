"""Safety properties of the logging-v2 simulator (run with pytest).

* the loopback proxy refuses every target except the local fake upstream, so a
  misconfigured simulated account can never reach a real upstream;
* the fake upstream reports which internal request-number headers reached it,
  which is how the journey proves the mirror strips them.
"""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fake_upstream_server  # noqa: E402
import loopback_proxy  # noqa: E402

RID = "a" * 32


async def _request(port: int, raw: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(raw)
    await writer.drain()
    data = await asyncio.wait_for(reader.read(), 5)
    writer.close()
    return data


def test_proxy_refuses_every_target_but_the_fake_upstream():
    async def run():
        server = await asyncio.start_server(loopback_proxy.handler("127.0.0.1:18950"), "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            plain = await _request(port, b"GET http://chatgpt.com/ HTTP/1.1\r\nhost: chatgpt.com\r\n\r\n")
            tunnel = await _request(port, b"CONNECT chatgpt.com:443 HTTP/1.1\r\nhost: chatgpt.com:443\r\n\r\n")
            other_port = await _request(port, b"GET http://127.0.0.1:18951/ HTTP/1.1\r\nhost: x\r\n\r\n")
        finally:
            server.close()
            await asyncio.wait_for(server.wait_closed(), 5)
        return plain, tunnel, other_port

    for response in asyncio.run(run()):
        assert response.startswith(b"HTTP/1.1 403")


def test_proxy_forwards_origin_form_and_upstream_reports_leaked_headers(capsys):
    async def run():
        upstream = fake_upstream_server.LoggingFakeUpstream()
        await upstream.start()
        allowed = f"127.0.0.1:{upstream.port}"
        server = await asyncio.start_server(loopback_proxy.handler(allowed), "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            response = await _request(port, (
                f"GET http://{allowed}/ HTTP/1.1\r\nhost: {allowed}\r\n"
                f"x-request-id: {RID}\r\nconnection: close\r\n\r\n").encode())
        finally:
            server.close()
            await asyncio.wait_for(server.wait_closed(), 5)
            await upstream.stop()
        return upstream, response

    upstream, response = asyncio.run(run())
    assert response.startswith(b"HTTP/1.1 200")
    # Absolute-form request line was rewritten to origin form for the upstream.
    assert [s.target for s in upstream.seen] == ["/"]
    line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert line["route"] == "/" and line["leaked_internal_headers"] == ["x-request-id"]
