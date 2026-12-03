"""Single control-process health collector; customer reads never trigger probes."""
import asyncio
import logging

import httpx

from . import clock, health


async def cycle(db, client, entry_key):
    accounts=await db.read(lambda c:health.due_on(c,clock.now()))
    for account_id in accounts:
        try:
            async with asyncio.timeout(45):
                response=await client.post('/internal/probe',json={'account_id':account_id},
                    headers={'x-mirror-internal-key':entry_key})
                response.raise_for_status()
                observation=response.json()
                if not isinstance(observation,dict):raise ValueError('invalid_probe')
        except (httpx.HTTPError,ValueError,TimeoutError):
            # Neither HTTP bodies nor exception strings may enter diagnostics.
            await db.run(lambda c:health.record_probe_failed(c,account_id,'mirror_probe_unavailable',clock.now()))
        else:
            await db.run(lambda c:health.record_on(c,account_id,observation,clock.now()))
    await db.run(lambda c:health.purge_events_on(c,clock.now()))
    return len(accounts)


async def run(db, mirror_url, entry_key):
    async with httpx.AsyncClient(base_url=mirror_url,timeout=40,follow_redirects=False,trust_env=False) as client:
        while True:
            try:
                await cycle(db,client,entry_key)
            except Exception:
                logging.getLogger(__name__).warning('health_collection_cycle_failed')
            await asyncio.sleep(60)
