"""Single control-process health collector; customer reads never trigger probes."""
import asyncio
import logging

import httpx

from . import clock, health, runtime


async def cycle(db, client, entry_key):
    accounts=await db.read(lambda c:health.due_on(c,clock.now()))
    for account_id in accounts:
        # P0.3：探针也走 owner。控制面只知道"这个号归谁"，就把这个号当前的
        # owner 实例 id 带上；镜像那边不是 owner 会拒绝（409）。没有 owner
        # 的号保持旧行为——兼容期里不许因为护栏本身让探活失效。
        owner = await db.read(
            lambda c: runtime.owner_instance_on(c, account_id, clock.now()))
        body = {'account_id': account_id}
        if owner:
            body['instance_id'] = owner
        try:
            async with asyncio.timeout(45):
                response=await client.post('/internal/probe',json=body,
                    headers={'x-mirror-internal-key':entry_key})
                if response.status_code == 409:
                    # 镜像说"我不是这个号的 owner"。这不是"镜像不可达"，
                    # 而是一条要人看的归属事实：探测结果不能记成号的状态。
                    await db.run(lambda c:health.record_probe_failed(
                        c, account_id, 'probe_not_owner', clock.now()))
                    continue
                response.raise_for_status()
                observation=response.json()
                if not isinstance(observation,dict):raise ValueError('invalid_probe')
        except (httpx.HTTPError,ValueError,TimeoutError):
            # Neither HTTP bodies nor exception strings may enter diagnostics.
            await db.run(lambda c:health.record_probe_failed(c,account_id,'mirror_probe_unavailable',clock.now()))
        else:
            # 探测期间归属可能已经变了（旧 owner 崩溃、新 owner 接管）。
            # 那份结果属于**探测开始时**的实例，不能记到新 owner 的账号上。
            still_owner = await db.read(
                lambda c: runtime.owner_instance_on(c, account_id, clock.now()))
            if owner and still_owner != owner:
                await db.run(lambda c:health.record_probe_failed(
                    c, account_id, 'probe_owner_changed', clock.now()))
                continue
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
