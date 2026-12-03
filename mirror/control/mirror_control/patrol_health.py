"""Fresh, read-only account proof from the account's own mirror runtime."""
import asyncio

import httpx

from . import clock, health, live_pool, runtime

STAGES = frozenset({'bootstrap','page','token','identity','plan','egress','complete'})
IDENTITY = frozenset({'verified','anonymous','account_mismatch','identity_missing','unverified'})
TIER = frozenset({'verified','not_paid','account_missing','schema_unknown','plan_unknown','unverified'})


def proof_on(c, aid):
    row = c.execute(f"""SELECT p.binding_revision,p.tier,p.egress_id,p.upstream_email,
        c.version,c.cookie_expires,e.exit_ip
        FROM ({live_pool.ACCOUNTS}) p
        LEFT JOIN account_credentials c ON c.account_id=p.account_id AND c.version=(
            SELECT max(version) FROM account_credentials WHERE account_id=p.account_id)
        LEFT JOIN egress e ON e.egress_id=p.egress_id
        WHERE p.account_id=?""", (aid,)).fetchone()
    return (tuple(row), runtime.owner_instance_on(c, aid, clock.now())) if row else None


async def observe(db, client, entry_key, aid, revision, lock):
    def result(state, stage, **fields):
        return dict(state=state, stage=stage, checked_at=clock.now(), **fields)

    async with lock:
        before = await db.read(lambda c: proof_on(c, aid))
        if before is None or before[0][0] != revision:
            return result('account_changed', 'binding')
        (_, tier, _, _, version, cookie_expires, exit_ip), owner = before
        if version is None:
            return result('no_credential', 'credential')
        try:
            async with asyncio.timeout(43):
                response = await client.post('/internal/probe',
                    json={'account_id':aid, **({'instance_id':owner} if owner else {})},
                    headers={'x-mirror-internal-key':entry_key})
                response.raise_for_status()
                probe = response.json()
            if not isinstance(probe,dict) or probe.get('account_id')!=aid:
                return result('probe_failed','identity')
            if probe.get('state')=='absent':
                return result('absent','bootstrap')
            if not probe.get('instance_id') or (owner and probe['instance_id']!=owner):
                return result('probe_failed','ownership')
        except (httpx.HTTPError, TimeoutError, ValueError):
            return result('probe_failed','transport')
        if await db.read(lambda c: proof_on(c, aid)) != before:
            return result('account_changed','binding')
        stage = probe.get('probe_stage')
        stage = stage if isinstance(stage,str) and stage in STAGES else 'unknown'
        at = clock.now()
        try:
            state, _ = health.classify(probe, local_version=version,
                session_expired=health._session_token_expired(cookie_expires, at))
        except (TypeError, ValueError):
            return result('probe_failed','schema')
        plan = probe.get('plan_type')
        if (probe.get('identity_state')=='verified' and probe.get('page')==200
                and probe.get('api')==200 and probe.get('plan_status')==200):
            if tier=='free' and plan=='free' and state=='api_mismatch' and probe.get('tier_state')=='not_paid':
                state = 'ok'  # Mirror uses "not_paid" for an explicitly verified free plan.
            elif isinstance(plan,str) and plan in ('free','plus','pro') and plan!=tier:
                state = 'tier_mismatch'
        if exit_ip and probe.get('exit_ip') and probe['exit_ip']!=exit_ip and state in ('ok','soft_limited'):
            state = 'egress_drift'
        if state=='ok' and probe.get('credential_version')!=version:
            return result('probe_failed','credential')
        if stage=='complete':
            stage = {'session_dead':'identity','stale_credential':'credential',
                     'anonymous_credential':'identity','api_mismatch':'identity',
                     'tier_mismatch':'plan','egress_drift':'egress'}.get(state,stage)
        def choice(field, allowed):
            value = probe.get(field)
            return value if isinstance(value,str) and value in allowed else ''
        def status(field):
            value = probe.get(field)
            return value if type(value) is int and 100<=value<=599 else 0
        return result(state,stage,page_status=status('page'),api_status=status('api'),
                      signed_in=int(probe.get('signed_in') is True),
                      identity_state=choice('identity_state',IDENTITY),
                      tier_state=choice('tier_state',TIER),
                      plan_seen=choice('plan_type',{'free','plus','pro','guest'}))
