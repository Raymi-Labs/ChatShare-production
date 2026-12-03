"""Scoped administrator API for the private commercial QA runner."""
import asyncio
import json
import re
from uuid import UUID

from fastapi import Request

from .service import BusinessError
from .skill_policy import require_operator


SOCKET = '/run/chatshare-qa-runner/runner.sock'
TARGET = re.compile(r'[A-Za-z0-9_-]{1,80}')


async def call_runner(payload):
    try:
        async with asyncio.timeout(38):
            reader, writer = await asyncio.open_unix_connection(SOCKET, limit=1024)
            try:
                writer.write(json.dumps(payload).encode()+b'\n')
                await writer.drain()
                raw = await reader.readline()
            finally:
                writer.close()
                await writer.wait_closed()
        reply = json.loads(raw)
        if not raw.endswith(b'\n') or not isinstance(reply,dict):
            raise ValueError()
    except (OSError, TimeoutError, ValueError, RecursionError):
        raise BusinessError('qa_result_unknown',503) from None
    return reply


def install(app, settings, user, body, audit):
    if not settings.management_qa_enabled:
        return

    @app.post('/api/manage/skill/qa-seat/{run_id}/{action}')
    async def qa_seat(request: Request, run_id: str, action: str):
        who = user(request, True)
        require_operator(who, settings)
        try:
            valid = action in ('open','close','status') and UUID(run_id).version==4 and str(UUID(run_id))==run_id
        except ValueError:
            valid = False
        data = await body(request)
        if (not valid or set(data) != ({'account_id'} if action=='open' else set())
                or (action=='open' and (not isinstance(data['account_id'],str)
                                        or not TARGET.fullmatch(data['account_id'])))):
            raise BusinessError('invalid_qa_request',422)
        actor = 'admin:'+who['id']
        if action!='status':
            audit(actor,'management.qa_' + action,run_id,'account=' + data['account_id'] if action=='open' else '')
        reply = await call_runner(dict(op=action,run_id=run_id,actor=actor,**data))
        errors = {'forbidden':403,'qa_borrow_rejected':409,'qa_offer_failed_returned':409,
                  'qa_acceptance_unavailable':503}
        if reply.get('error') in errors:
            raise BusinessError(reply['error'],errors[reply['error']])
        result = reply.get('result')
        if (not isinstance(result,dict) or result.get('run_id') != run_id
                or result.get('state') not in {'open':('offered',), 'close':('released','not_found'),
                                               'status':('held','released','expired','not_found')}[action]):
            raise BusinessError('qa_result_unknown',503)
        clean = {'state':result['state'],'run_id':run_id}
        if type(result.get('expires_at')) is int:
            clean['expires_at'] = result['expires_at']
        if isinstance(result.get('account_id'),str) and TARGET.fullmatch(result['account_id']):
            clean['account_id'] = result['account_id']
        return clean
