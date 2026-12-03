"""Run in the immutable worker against approved test sessions; print booleans only.

The protected fixture is /run/private/release-probe.json (0600), with environment_id,
base, chat, sessions (two site session strings), and a prepared send request with
body and optional headers. Never supply credentials through argv or probe output.
"""
import asyncio
import json
import os
from pathlib import Path
import re
import stat
import sys
from urllib.parse import urlsplit
import httpx
from mirror import seats
from mirror.app import SEND_PATH


async def probe(doc, fixture, key, *, transport=None):
    target = doc['target']
    if any(fixture.get(k) != target[k] for k in ('environment_id','base','chat')):
        raise ValueError('probe environment mismatch')
    if os.environ.get('CARPOOL_ENVIRONMENT_ID') != target['environment_id']:
        raise ValueError('worker environment mismatch')
    if not key or len(fixture['sessions']) != 2:
        raise ValueError('two test sessions required')
    base, chat = target['base'].rstrip('/'), target['chat'].rstrip('/')
    # Fixed loopback publication from the release Compose, never a fixture URL.
    internal = 'http://127.0.0.1:60412'
    proof = {'environment_id':target['environment_id']}
    grants = []
    async with asyncio.timeout(150):
        async with httpx.AsyncClient(trust_env=False, timeout=30, follow_redirects=False, transport=transport) as client:
            for sid in fixture['sessions']:
                client.cookies.clear()
                response = await client.post(base+'/chat/enter', headers={'Cookie':'cs_sid='+sid,'Origin':base})
                location = response.headers.get('location','')
                parsed=urlsplit(location)
                expected=urlsplit(chat)
                if response.status_code!=303 or (parsed.scheme,parsed.netloc,parsed.path)!=(expected.scheme,expected.netloc,'/enter'):
                    raise ValueError('entry issue failed')
                entered = await client.get(location)
                if entered.status_code!=303:
                    raise ValueError('entry consume failed')
                cookie=client.cookies.get(seats.COOKIE)
                grant=seats.read_pass(seats.pass_key(key),cookie)
                if grant is None:
                    raise ValueError('entry pass invalid')
                body={'grant_id':grant.grant_id,'account_id':grant.account_id,'seat':grant.seat,'binding_id':grant.binding_id}
                checked=await client.post(internal+'/internal/entry/validate',json=body,headers={'x-carpool-key':key})
                if checked.status_code!=200 or checked.json().get('valid') is not True:
                    raise ValueError('entry validation failed')
                grants.append((body,cookie))
            if grants[0][0]['binding_id']==grants[1][0]['binding_id']:
                raise ValueError('probe sessions must have distinct bindings')
            cross={**grants[0][0],'binding_id':grants[1][0]['binding_id']}
            rejected=await client.post(internal+'/internal/entry/validate',json=cross,headers={'x-carpool-key':key})
            if rejected.status_code!=403 or rejected.json().get('valid') is not False:
                raise ValueError('cross binding accepted')
            proof.update(entry_consume=True,entry_validate=True,binding_isolation=True)
            request=fixture['send_request']
            # Only runtime/sentinel request headers, never authority or route overrides.
            headers=request.get('headers',{})
            allowed={'openai-sentinel-chat-requirements-token','openai-sentinel-proof-token','openai-sentinel-turnstile-token'}
            if set(headers)-allowed: raise ValueError('unsupported probe headers')
            client.cookies.clear()
            done=False; failed=False; assistant=False; pending=''
            async with client.stream('POST',chat+'/'+SEND_PATH,json=request['body'],
                headers={**headers,'Cookie':seats.COOKIE+'='+grants[0][1],'Origin':chat,'Accept':'text/event-stream'}) as response:
                if response.status_code!=200 or 'text/event-stream' not in response.headers.get('content-type',''):
                    raise ValueError('send refused')
                async for chunk in response.aiter_text():
                    pending+=chunk.replace('\r\n','\n')
                    if len(pending)>2_000_000: raise ValueError('probe response too large')
                    while '\n\n' in pending:
                        frame,pending=pending.split('\n\n',1)
                        data='\n'.join(line[5:].lstrip(' ') for line in frame.splitlines() if line.startswith('data:'))
                        if data=='[DONE]': done=True; continue
                        if not data: continue
                        event=json.loads(data)
                        done |= event.get('type')=='message_stream_complete'
                        failed |= bool(event.get('error')) or event.get('type')=='error'
                        message=event.get('message') or {}
                        assistant |= message.get('author',{}).get('role')=='assistant' and bool(message.get('content',{}).get('parts'))
            if not done or failed or not assistant: raise ValueError('send incomplete')
            proof['send_completed']=True
    return proof


if __name__=='__main__':
    try:
        doc=json.load(sys.stdin)
        path=Path('/run/private/release-probe.json')
        info=path.lstat()
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode)!=0o600:
            raise ValueError('probe fixture permissions')
        fixture=json.loads(path.read_text())
        result=asyncio.run(probe(doc,fixture,os.environ.get('CARPOOL_ENTRY_KEY','')))
        print(json.dumps(result))
    except Exception:
        raise SystemExit('release protocol probe failed')
