"""Single control-process health collector; customer reads never trigger probes."""
import asyncio
import logging

import httpx

from . import clock, health, runtime


async def manual_probe(db, client, entry_key, account_id, actor):
    from fastapi import HTTPException

    from . import audit

    def snapshot(c):
        return c.execute(
            "SELECT status,revision,binding_revision,(SELECT max(version) FROM account_credentials"
            " WHERE account_id=?) FROM accounts WHERE account_id=?", (account_id, account_id)).fetchone()

    def begin(c):
        at = clock.now()
        row = snapshot(c)
        if not row:
            raise HTTPException(404)
        if row[0] != 'active' or row[3] is None:
            return None, '', 'paused' if row[0] != 'active' else 'no_credential'
        if c.execute("SELECT 1 FROM audit_events WHERE action='health.manual_probe' AND target=?"
                     " AND created_at>? LIMIT 1", (account_id, at-60)).fetchone():
            raise HTTPException(429, 'probe_cooldown')
        audit.record_on(c, actor, 'health.manual_probe', account_id, '', at)
        return tuple(row), runtime.owner_instance_on(c, account_id, at), ''

    before, owner, skipped = await db.run(begin)
    def result(state, status):
        return {'account_id': account_id, 'state': state, 'probe_status': status}
    if skipped:
        return result(skipped, 'not_run')
    try:
        async with asyncio.timeout(43):
            response = await client.post('/internal/probe',
                json={'account_id': account_id, **({'instance_id': owner} if owner else {})},
                headers={'x-mirror-internal-key': entry_key})
            response.raise_for_status()
            observation = response.json()
            if (not isinstance(observation, dict) or not observation
                    or (owner and observation.get('instance_id', owner) != owner)):
                raise ValueError('invalid_observation')
    except (httpx.HTTPError, ValueError, TimeoutError):
        return result('probe_failed', 'inconclusive')

    def commit(c):
        at = clock.now()
        row = snapshot(c)
        current_owner = runtime.owner_instance_on(c,account_id,at)
        if (not row or tuple(row) != before
                or (owner and owner != current_owner)
                or (current_owner and observation.get('instance_id') != current_owner)):
            return result('account_changed', 'inconclusive')
        state = health.record_on(c, account_id, observation, at, accumulate=False)
        evidence = c.execute('SELECT checked_at,page_status,api_status,signed_in,identity_state,tier_state'
                             ' FROM account_health WHERE account_id=?', (account_id,)).fetchone()
        return {**result(state, 'inconclusive' if state in ('absent','unknown','probe_failed') else 'observed'),
                **dict(evidence)}

    return await db.run(commit)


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


async def run(db, mirror_url, entry_key, *, lock=None):
    async with httpx.AsyncClient(base_url=mirror_url,timeout=40,follow_redirects=False,trust_env=False) as client:
        while True:
            try:
                if lock is None:
                    await cycle(db,client,entry_key)
                else:
                    async with lock:
                        await cycle(db,client,entry_key)
            except Exception:
                logging.getLogger(__name__).warning('health_collection_cycle_failed')
            await asyncio.sleep(60)
