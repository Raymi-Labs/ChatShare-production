"""Actual local execution ownership, separate from durable uncertain work."""
import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field

from .observability import internal_headers

TTL = {'chat':900, 'upload':1800, 'research':7200}
BOOT = int(time.time())


@dataclass
class Execution:
    kind: str
    task: asyncio.Task
    last_progress: float = field(default_factory=time.monotonic)
    last_key: str = ''
    cancelling: bool = False

    def progress(self, payload):
        # Caller supplies parsed business content, never heartbeat frames.
        key=hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        if key != self.last_key:
            self.last_key=key
            self.last_progress=time.monotonic()


def register(pool, task_id, kind, resources):
    live=getattr(pool,'_task_executions',None)
    if live is None:live=pool._task_executions={}
    entry=Execution(kind,asyncio.current_task())
    live[task_id]=entry
    # Release callback runs only after owned responses close; retained stream
    # ownership carries this through client disconnection.
    resources.releases.append(lambda:live.pop(task_id,None))
    return entry


async def tick(pool):
    live=getattr(pool,'_task_executions',{})
    now=time.monotonic()
    for entry in tuple(live.values()):
        if now-entry.last_progress>=TTL[entry.kind] and not entry.cancelling:
            entry.cancelling=True
            entry.task.cancel()
    # Cancellation does not prove cleanup. Keep reporting ownership until the
    # resource callback really runs, even if cancellation or close is slow.
    from curl_cffi.requests import AsyncSession
    async with AsyncSession() as client:
        r=await client.post(pool._sync._origin+'/internal/tasks/execution-snapshot',
            headers=internal_headers(pool._sync._key),json={'boot_at':BOOT,'active':list(live)},timeout=5)
        if r.status_code!=200:raise RuntimeError('Execution snapshot unavailable')


async def run(pool):
    while True:
        try:await tick(pool)
        except Exception:logging.getLogger(__name__).warning('execution snapshot unavailable')
        await asyncio.sleep(15)


def history_progress(task, history):
    """Fingerprint only the exact captured assistant, not other users/turns."""
    if not isinstance(history,dict) or history.get('conversation_id')!=task.get('conversation_id'):return ''
    messages=history.get('messages',[])
    if isinstance(history.get('mapping'),dict):
        messages=[n.get('message') for n in history['mapping'].values() if isinstance(n,dict)]
    if not isinstance(messages,list):return ''
    for m in messages:
        if isinstance(m,dict) and m.get('id')==task.get('message_id') and m.get('author',{}).get('role')=='assistant':
            content=m.get('content')
            if content:
                return hashlib.sha256(json.dumps(content,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return ''
