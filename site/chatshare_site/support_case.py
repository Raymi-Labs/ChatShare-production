"""Admin-only case lookup over a fixed-purpose local socket."""
import asyncio
import json
import re

from fastapi import Request
from fastapi.responses import JSONResponse

from .service import BusinessError

SOCKET = '/run/chatshare-admin-case/reader.sock'
LIMIT = 512 * 1024
KEY = re.compile(r'(?:[A-Za-z0-9_-]{6,128}|[^\s@]+@[^\s@]+\.[^\s@]+)')


async def lookup(key, hours):
    try:
        async with asyncio.timeout(15):
            reader, writer = await asyncio.open_unix_connection(SOCKET, limit=LIMIT)
            try:
                writer.write(json.dumps(dict(op='support_case',key=key,hours=hours)).encode()+b'\n')
                await writer.drain()
                raw = await reader.readline()
            finally:
                writer.close()
                await writer.wait_closed()
        if not raw.endswith(b'\n') or len(raw)>LIMIT:
            raise ValueError('invalid response')
        envelope = json.loads(raw)
        result = envelope.get('result') if isinstance(envelope,dict) else None
        if not isinstance(result,dict) or not isinstance(result.get('sources'),dict):
            raise ValueError('invalid response')
        return result
    except (OSError, TimeoutError, ValueError, RecursionError):
        raise BusinessError('support_case_unavailable',503) from None


def install(app, user, body, audit):
    @app.post('/api/manage/support-case')
    async def query(request: Request):
        who = user(request,True)
        data = await body(request)
        if not isinstance(data,dict) or not {'key'} <= data.keys() <= {'key','hours'}:
            raise BusinessError('invalid_support_lookup',422)
        key,hours = data['key'],data.get('hours',72)
        if (not isinstance(key,str) or len(key)>254 or not KEY.fullmatch(key)
                or type(hours) is not int or not 1<=hours<=336):
            raise BusinessError('invalid_support_lookup',422)
        result = await lookup(key,hours)
        # Never record the submitted identifier, contents, or raw broker errors.
        audit(who['id'],'management.support_case','', 'email' if '@' in key else 'identifier')
        return JSONResponse(result,headers={'Cache-Control':'no-store'})
