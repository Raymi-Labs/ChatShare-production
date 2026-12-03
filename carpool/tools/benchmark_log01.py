"""Synthetic local LOG-01 measurements; no upstream, users, or production IO.

Run from carpool: python tools/benchmark_log01.py --requests 300 --events 5000
"""

import argparse
import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import FastAPI
import httpx
from carpool.db import Db
from carpool.logging import Event
from carpool.observability import TraceMiddleware
from carpool.observability.storage import store_for
from carpool.console.logs import events_on


def quantiles(samples):
    values = sorted(samples)
    return {
        f"p{q}_ms": round(
            values[min(len(values) - 1, int(len(values) * q / 100))] * 1000, 3
        )
        for q in (50, 95, 99)
    }


async def measure(root, enabled, n):
    db = Db(root / ("on.db" if enabled else "off.db"))
    db.migrate()
    writer = store_for(db) if enabled else None
    app = FastAPI()

    @app.get("/probe")
    async def probe():
        return {"ok": await db.read(lambda c: c.execute("SELECT 1").fetchone()[0])}

    if enabled:
        app.add_middleware(TraceMiddleware, writer=writer)
    stop = asyncio.Event()

    async def drain():
        while not stop.is_set():
            await asyncio.to_thread(writer.flush)
            await asyncio.sleep(0.005)

    task = asyncio.create_task(drain()) if writer else None
    samples = []
    semaphore = asyncio.Semaphore(10)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://synthetic"
    ) as client:

        async def request():
            async with semaphore:
                start = time.perf_counter()
                result = await client.get("/probe")
                assert result.status_code == 200
                samples.append(time.perf_counter() - start)

        start = time.perf_counter()
        await asyncio.gather(*(request() for _ in range(n)))
        duration = time.perf_counter() - start
    stop.set()
    if task:
        await task
        while writer.status()["backlog"]:
            await asyncio.to_thread(writer.flush)
    assert (
        db.read_now(
            lambda c: c.execute("SELECT count(*) FROM log_events").fetchone()[0]
        )
        == 0
    )
    db.close()
    return dict(
        **quantiles(samples),
        requests=n,
        concurrency=10,
        requests_per_second=round(n / duration, 1),
    )


async def main(args):
    scratch = Path("work")
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="log01-perf-", dir=scratch) as directory:
        root = Path(directory)
        result = {
            "mode": "local ASGI, synthetic SQLite, concurrency 10; no network or browser"
        }
        result["off"] = await measure(root, False, args.requests)
        result["on"] = await measure(root, True, args.requests)
        db = Db(root / "throughput.db")
        db.migrate()
        writer = store_for(db)
        start = time.perf_counter()
        for offset in range(0, args.events, 100):
            assert writer.accept(
                [
                    Event("worker", "ingress", "http.response", request_id=str(i))
                    for i in range(offset, min(args.events, offset + 100))
                ]
            )
        accepted = time.perf_counter() - start
        queued = writer.status()["backlog"]
        start = time.perf_counter()
        while writer.status()["backlog"]:
            writer.flush()
        drain_seconds = time.perf_counter() - start
        assert (
            writer.db.read_now(
                lambda c: c.execute("SELECT count(*) FROM log_events").fetchone()[0]
            )
            == args.events
        )
        start = time.perf_counter()
        for _ in range(100):
            rows = db.read_now(
                lambda c: events_on(c, {"view": "all"}, int(time.time()))
            )
            assert len(rows) == min(args.events, 100)
        result["storage"] = dict(
            events=args.events,
            envelopes=queued,
            accept_events_per_second=round(args.events / accepted, 1),
            drain_events_per_second=round(args.events / drain_seconds, 1),
            backlog_drain_seconds=round(drain_seconds, 3),
            query_100_rows_mean_ms=round((time.perf_counter() - start) * 10, 3),
            accounted_bytes=writer.status()["bytes"],
        )
        print(json.dumps(result, indent=2))
        writer.close()
        writer.db.close()
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--requests", type=int, default=300)
    parser.add_argument("--events", type=int, default=5000)
    asyncio.run(main(parser.parse_args()))
