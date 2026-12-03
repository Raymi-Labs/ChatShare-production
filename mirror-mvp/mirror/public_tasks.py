"""Public work classification and client-independent stream lifetime.

This module deliberately does not infer upstream completion from disconnects.
The durable task protocol is owned by the public site, not the browser.
"""
from __future__ import annotations

import asyncio
import time
from .capabilities import is_upload_processing

# Loaded before the app accepts requests; fixed for this process, never per poll.
RECOVERY_BOOT_AT = int(time.time())


def kind(path: str, method: str, body: bytes) -> str | None:
    if method not in ('POST', 'PUT'):
        return None
    if path == 'backend-api/f/conversation':
        # User text may mention a connector. Only trusted creation frames can
        # upgrade work to research; request-body substring matching cannot.
        return 'chat'
    if (path in ('backend-api/files', 'backend-api/files/upload_reservations')
            or is_upload_processing(path) or path.startswith('upload/')):
        return 'upload'
    return None


class DetachedStream:
    """Drain an accepted upstream response even if its browser disconnects.

    A bounded queue limits memory. A slow connected consumer gets backpressure;
    a disconnected consumer gets no retained response body. Exceptions propagate
    to connected consumers, while task failure remains available to the owner.
    """
    def __init__(self, source, *, on_finished=None, interrupted=None):
        self.source = source
        self.queue = asyncio.Queue(maxsize=16)
        self.disconnected = asyncio.Event()
        self.on_finished = on_finished
        self.error = None
        self.done = asyncio.Event()
        self.task = asyncio.create_task(self._drain())
        self.watcher=asyncio.create_task(self._watch(interrupted)) if interrupted else None
        if self.watcher:self.task.add_done_callback(lambda _:self.watcher.cancel())

    async def _watch(self, interrupted):
        while not self.task.done():
            await asyncio.sleep(2)
            try:
                if await interrupted():
                    self.task.cancel()
                    return
            except Exception:
                # A control outage is not evidence of an operator stop.
                continue

    async def _put(self, chunk):
        if self.disconnected.is_set():
            return
        put = asyncio.create_task(self.queue.put(chunk))
        stopped = asyncio.create_task(self.disconnected.wait())
        try:
            await asyncio.wait((put, stopped), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (put, stopped):
                if not task.done():
                    task.cancel()
            await asyncio.gather(put, stopped, return_exceptions=True)

    async def _drain(self):
        try:
            async for chunk in self.source:
                await self._put(chunk)
        except BaseException as exc:
            self.error = exc
        finally:
            try:
                await self.source.aclose()
                if self.on_finished:
                    await self.on_finished()
            finally:
                self.done.set()

    async def __aiter__(self):
        try:
            while True:
                if self.done.is_set() and self.queue.empty():
                    if self.error:
                        raise self.error
                    return
                get = asyncio.create_task(self.queue.get())
                done = asyncio.create_task(self.done.wait())
                try:
                    await asyncio.wait((get, done), return_when=asyncio.FIRST_COMPLETED)
                    if get.done():
                        yield get.result()
                finally:
                    for task in (get, done):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(get, done, return_exceptions=True)
        finally:
            self.disconnected.set()


class Busy(Exception):
    pass


async def track(source, *, kind, status, finish, observe=None, observe_chat=None):
    completion = Completion()
    clean_end = False
    last_chat = None
    try:
        async for chunk in source:
            if kind != 'upload':
                completion.feed(bytes(chunk))
                if completion.chat and completion.chat != last_chat and observe_chat:
                    observe_chat(*completion.chat)
                    last_chat = completion.chat
                if completion.research and observe:
                    observe(*completion.research)
                    observe = None
            yield chunk
        clean_end = True
    finally:
        await source.aclose()
        if status >= 400:
            finish('failed')
        elif clean_end and kind != 'research' and not completion.research and (kind == 'upload' or completion.done):
            finish('completed')
        # A reset is not proof of termination. Persisted work needs reconciliation.


class TaskClient:
    def __init__(self, sync):
        self.sync = sync

    async def start(self, who, task_id, task_kind):
        from curl_cffi.requests import AsyncSession
        async with AsyncSession() as client:
            answer = await client.post(self.sync._origin + '/internal/tasks/start',
                headers={'x-carpool-key': self.sync._key}, timeout=3,
                json=dict(grant_id=who.grant_id, account_id=who.account_id,
                          seat=who.seat, binding_id=who.binding_id,
                          task_id=task_id, kind=task_kind))
        if answer.status_code == 409:
            raise Busy()
        if answer.status_code != 200:
            raise RuntimeError('Public task admission unavailable')
        return answer.json()['lease_id']

    async def interrupted(self, lease_id, task_id="", worker=None, book=None):
        from curl_cffi.requests import AsyncSession
        async with AsyncSession() as client:
            answer=await client.get(self.sync._origin+'/internal/tasks/control',params={'lease_id':lease_id,'task_id':task_id},headers={'x-carpool-key':self.sync._key},timeout=3)
        if answer.status_code!=200 or answer.json().get('interrupted') is not True:return False
        task=answer.json().get('task',{})
        if worker and book and task.get('kind')=='chat' and task.get('conversation_id'):
            try:
                import json
                gate=worker.gate;token=await gate.access_token();origin=gate.settings.upstream_origin
                headers=gate.outbound_headers({'content-type':'application/json'},'POST',origin,authorization=f'Bearer {token}' if token else None)
                async with asyncio.timeout(8):
                    result=await gate.open(method='POST',url=origin+'/backend-api/stop_conversation',headers=headers,
                        body=json.dumps({'conversation_id':task['conversation_id']}).encode())
                    try:
                        # The follow-up state read is the oracle, not HTTP 200.
                        async for _ in result.stream():pass
                    finally:await result.close()
                    history=await _read_recovery(worker,'conversation/'+task['conversation_id'])
                    if chat_finished(book,task,history):self.finish(lease_id,task_id,'completed')
            except Exception:pass
        return True

    def finish(self, lease_id, task_id, state):
        # Existing durable outbox survives site outages and process restart.
        self.sync._put('tasks/finish', dict(lease_id=lease_id, task_id=task_id, state=state))

    def observe(self, lease_id, task_id, conversation_id, tool_id):
        self.sync._put('tasks/observe', dict(lease_id=lease_id, task_id=task_id,
            conversation_id=conversation_id, tool_id=tool_id))

    def observe_chat(self, lease_id, task_id, conversation_id, message_id):
        self.sync._put('tasks/observe-chat', dict(lease_id=lease_id, task_id=task_id,
            conversation_id=conversation_id, message_id=message_id))

    def observe_upload(self, lease_id, task_id, file_ids):
        self.sync._put('tasks/observe-upload', dict(lease_id=lease_id, task_id=task_id,
                                                 file_ids=sorted(set(file_ids))))


class Completion:
    def __init__(self):
        self.pending = b''
        self.done = False
        self.research = None
        self.chat = None

    def feed(self, chunk):
        import json
        import re
        self.pending += chunk
        while match := re.search(rb'\r?\n\r?\n', self.pending):
            frame, self.pending = self.pending[:match.start()], self.pending[match.end():]
            payload = b'\n'.join(line[5:].lstrip() for line in frame.splitlines() if line.startswith(b'data:'))
            if payload == b'[DONE]':
                self.done = True
            else:
                try:
                    event = json.loads(payload)
                    if isinstance(event, dict) and event.get('type') == 'message_stream_complete':
                        self.done = True
                    from . import research
                    event = research.obj(event)
                    if ('message' not in event and isinstance(event.get('v'), dict)
                            and event.get('p', '') == '' and event.get('o', 'add') == 'add'):
                        event = event['v']
                    message = research.obj(event.get('message'))
                    if (research.obj(message.get('author')).get('role') == 'assistant'
                            and research.identifier(message.get('id'))
                            and research.identifier(event.get('conversation_id'))):
                        self.chat = (event['conversation_id'], message['id'])
                    found = research.invocation(message)
                    if found and research.identifier(event.get('conversation_id')):
                        self.research = (event['conversation_id'], found[0])
                except (ValueError, UnicodeError):
                    pass
        if len(self.pending) > 1024*1024:
            raise ValueError('Oversize completion frame')


def research_finished(book, task, history):
    """Only an exact durable creation and its authoritative report can finish."""
    from . import research
    scoped = book.scoped(task['seat'], task['binding_id'])
    if not isinstance(history, dict) or history.get('conversation_id') != task['conversation_id']:
        return False
    research.observe_history(scoped, task['seat'], history)
    return any(r['conversation'] == task['conversation_id'] and r['tool'] == task['tool_id']
               and bool(r['reports']) for r in scoped.research_relations(task['seat']))


def research_cancelled(book, task, history):
    """Observed user stop is terminal only for the exact durable invocation."""
    from . import research
    scoped = book.scoped(task['seat'], task['binding_id'])
    if not isinstance(history, dict) or history.get('conversation_id') != task['conversation_id']:
        return False
    relation = next((r for r in scoped.research_relations(task['seat'])
                     if r['conversation'] == task['conversation_id'] and r['tool'] == task['tool_id']), None)
    if relation is None or not isinstance(history.get('messages'), list):
        return False
    for message in history['messages']:
        found = research.invocation(message)
        if not found or found[:2] != (relation['tool'], relation['session']):
            continue
        state = research.obj(found[2].get('widget_state'))
        if state.get('status') == 'user_stopped' and isinstance(state.get('research_stopped_at'), str) and state['research_stopped_at']:
            return True
    return False


def chat_finished(book, task, history):
    """Only the captured assistant or its final descendant in the same turn."""
    from . import research
    scoped = book.scoped(task['seat'], task['binding_id'])
    if (not scoped.owns(task['conversation_id'], task['seat'])
            or not isinstance(history, dict) or history.get('conversation_id') != task['conversation_id']
            or not research.identifier(task.get('message_id'))):
        return False
    mapping = history.get('mapping')
    if isinstance(mapping, dict):
        # A tool turn can end on a new assistant message after the stream dies.
        # Parent edges prove continuity; a sibling or a later user turn cannot.
        nodes = {key: node for key, node in mapping.items() if isinstance(node, dict)}
        roots = [key for key, node in nodes.items()
                 if research.obj(node.get('message')).get('id') == task['message_id']]
        if len(roots) != 1:
            return False
        root_message = research.obj(nodes[roots[0]].get('message'))
        if research.obj(root_message.get('author')).get('role') != 'assistant':
            return False
        children = {}
        for key, node in nodes.items():
            parent = node.get('parent')
            if isinstance(parent, str):
                children.setdefault(parent, []).append(key)
        pending, seen = [roots[0]], set()
        while pending:
            key = pending.pop()
            if key in seen:
                continue
            seen.add(key)
            message = research.obj(nodes[key].get('message'))
            role = research.obj(message.get('author')).get('role')
            if role not in ('assistant', 'tool'):
                continue
            if (role == 'assistant' and message.get('status') == 'finished_successfully'
                    and message.get('end_turn') is True):
                return True
            pending.extend(children.get(key, ()))
        return False
    messages = history.get('messages')
    if not isinstance(messages, list):
        return False
    return any(isinstance(m, dict) and m.get('id') == task['message_id']
               and research.obj(m.get('author')).get('role') == 'assistant'
               and m.get('status') == 'finished_successfully' and m.get('end_turn') is True
               for m in messages)


async def reconcile_observed_history(pool, who, history):
    """Reuse an owned foreground result instead of waiting for another poll.

    The authority supplies task references; the existing terminal oracle still
    proves the exact captured turn. No upstream request or time-based release.
    """
    if pool._sync is None or not isinstance(history, dict):
        return
    conversation = history.get('conversation_id')
    from .research import identifier
    if not identifier(conversation):
        return
    book = pool.ledger(who.account_id)
    if not book.scoped(who.seat, who.binding_id).owns(conversation, who.seat):
        return
    from curl_cffi.requests import AsyncSession
    try:
        async with AsyncSession() as client:
            answer = await client.get(pool._sync._origin + '/internal/tasks/pending',
                headers={'x-carpool-key': pool._sync._key}, timeout=1)
        if answer.status_code != 200:
            return
        for task in answer.json()['tasks']:
            if (task['kind'] == 'chat' and task['account_id'] == who.account_id
                    and task['seat'] == who.seat and task['binding_id'] == who.binding_id
                    and task['conversation_id'] == conversation
                    and chat_finished(book, task, history)):
                TaskClient(pool._sync).finish(task['lease_id'], task['task_id'], 'completed')
    except Exception as exc:
        # Reading history must remain available during an authority outage.
        # Durable background reconciliation remains responsible for retrying.
        import logging
        logging.getLogger(__name__).warning('foreground task reconciliation unavailable: %s',
                                            type(exc).__name__)


def upload_finished(book, task, metadata):
    scoped = book.scoped(task['seat'], task['binding_id'])
    files = task.get('file_ids', [])
    return (bool(files) and len(metadata) == len(files)
            and all(scoped.owns(f, task['seat']) and isinstance(m, dict)
                    and m.get('id') == f and m.get('state') == 'ready'
                    for f, m in zip(files, metadata)))


async def read_chat_history(worker, conversation_id):
    from . import research
    if not research.identifier(conversation_id):
        raise ValueError('Invalid chat reference')
    return await _read_recovery(worker, 'conversation/' + conversation_id)


async def read_research_history(worker, conversation_id):
    from . import research
    if not research.identifier(conversation_id):
        raise ValueError('Invalid research reference')
    return await _read_recovery(worker, 'conversations/' + conversation_id)


async def read_upload_metadata(worker, file_id):
    from . import research
    if not research.identifier(file_id):
        raise ValueError('Invalid file reference')
    return await _read_recovery(worker, 'files/' + file_id)


class RecoveryUnavailable(RuntimeError):
    """Safe upstream diagnostics; never includes a URL, body or identity."""
    def __init__(self, status, retry_after=None):
        self.status = status
        self.retry_after = retry_after
        super().__init__(f'Recovery unavailable (status={status}, retry_after={retry_after})')


def _recovery_retry(value):
    from email.utils import parsedate_to_datetime
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            seconds = parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            return None
    import math
    return min(900, max(0, math.ceil(seconds))) if math.isfinite(seconds) else None


async def _read_recovery(worker, path):
    gate = worker.gate
    token = await gate.access_token()
    origin = gate.settings.upstream_origin
    headers = gate.outbound_headers({'accept': 'application/json'}, 'GET', origin,
                                    authorization=f'Bearer {token}' if token else None)
    upstream = await gate.open(method='GET', url=f'{origin}/backend-api/{path}',
                               headers=headers, body=b'', learn=False)
    try:
        if upstream.status != 200:
            raise RecoveryUnavailable(upstream.status, _recovery_retry(upstream.header('retry-after')))
        from .app import _read_bounded
        import json
        return json.loads(await _read_bounded(upstream))
    finally:
        await upstream.close()


async def stop_known_task(worker, book, task):
    """Attempt only the captured owned task; a successful POST is not terminal proof."""
    from . import research
    import json
    scoped = book.scoped(task['seat'], task['binding_id'])
    if not scoped.owns(task.get('conversation_id', ''), task['seat']):
        return
    path = 'backend-api/stop_conversation'
    body = {'conversation_id': task['conversation_id']}
    if task['kind'] == 'research':
        relation = next((r for r in scoped.research_relations(task['seat'])
            if r['conversation'] == task['conversation_id'] and r['tool'] == task['tool_id']), None)
        if not relation:
            return
        path = research.CONTROL
        body = {'app_uri': research.APP, 'method': 'tools/call',
            'params': {'name': 'stop', 'arguments': {'session_id': relation['session']}},
            'conversation_id': relation['conversation'], 'message_id': relation['tool']}
    elif task['kind'] != 'chat':
        return
    gate = worker.gate
    token = await gate.access_token()
    origin = gate.settings.upstream_origin
    headers = gate.outbound_headers({'content-type':'application/json'}, 'POST', origin,
        authorization=f'Bearer {token}' if token else None)
    result = await gate.open(method='POST', url=origin+'/'+path, headers=headers,
        body=json.dumps(body).encode())
    try:
        from .app import _read_bounded
        await _read_bounded(result)
    finally:
        await result.close()


async def maintenance_worker(pool, task):
    # This Gate is local to reconciliation, never cached in the serving pool.
    from curl_cffi.requests import AsyncSession
    from .accounts import Account, settings_for
    from .upstream import Gate
    from types import SimpleNamespace
    async with AsyncSession() as client:
        response = await client.get(pool._sync._origin+'/internal/tasks/recovery-credentials',
            params={key:task[key] for key in ('account_id','lease_id','task_id')},
            headers={'x-carpool-key':pool._sync._key}, timeout=3)
    if response.status_code != 200:
        return None
    gate = Gate(settings_for(pool.template, Account.from_json(response.json())))
    return SimpleNamespace(gate=gate)


async def reconcile_once(pool):
    """Read only upstream recovery; no stop, restart or replay of user work."""
    from curl_cffi.requests import AsyncSession
    from .lifetime import Resources, current
    sync = pool._sync
    tasks, cursor = [], None
    async with AsyncSession() as client:
        while True:
            params = {'mirror_boot': RECOVERY_BOOT_AT}
            if cursor:
                params.update(after_at=cursor[0], after_id=cursor[1])
            answer = await client.get(sync._origin + '/internal/tasks/pending',
                headers={'x-carpool-key': sync._key}, params=params, timeout=3)
            if answer.status_code != 200:
                raise RuntimeError('Public recovery authority unavailable')
            page = answer.json()
            tasks.extend(page['tasks'])
            following = page.get('next')
            if not following:
                break
            if cursor and tuple(following) <= tuple(cursor):
                raise RuntimeError('Public recovery cursor did not advance')
            cursor = following
    # A measured shared read bucket is only 3/minute. Recovery gets at most
    # one resource per account per 90s, leaving headroom for foreground reads.
    # State belongs to this pool, not a user/seat, and contains no response body.
    states = getattr(pool, '_recovery_poll_state', None)
    if states is None:
        states = pool._recovery_poll_state = {}
    active = {t['account_id'] for t in tasks}
    for account in set(states) - active:
        del states[account]
    def resource(t):
        return (t['kind'], tuple(t.get('file_ids', [])) if t['kind'] == 'upload'
                else t.get('conversation_id', ''))
    # Rotate after the last attempted resource, so an unfinished old turn does
    # not starve newer recoverable turns on the same account.
    ordered = []
    for account in dict.fromkeys(t['account_id'] for t in tasks):
        group = [t for t in tasks if t['account_id'] == account]
        last = states.get(account, {}).get('last')
        keys = list(dict.fromkeys(resource(t) for t in group))
        if last in keys:
            pivot = keys.index(last) + 1
            keys = keys[pivot:] + keys[:pivot]
        ordered.extend(t for key in keys for t in group if resource(t) == key)
    snapshots = {}
    for task in ordered:
        if task['kind'] not in ('research', 'chat', 'upload'):
            continue
        account = task['account_id']
        state = states.setdefault(account, {'next': 0, 'failures': 0})
        key = (account, resource(task))
        if key not in snapshots and time.monotonic() < state['next']:
            continue
        resources = Resources()
        context = current.set(resources)
        recovery = None
        try:
            if task.get('release_reason') == 'admin_maintenance':
                recovery = await maintenance_worker(pool, task)
                worker = recovery
            else:
                worker = await pool.worker(task['account_id'])
            if worker is None:
                continue
            book = pool.ledger(task['account_id'])
            scoped = book.scoped(task['seat'], task['binding_id'])
            if task['kind'] in ('chat', 'research') and not scoped.owns(task.get('conversation_id', ''), task['seat']):
                continue
            if recovery and task['kind'] in ('chat', 'research'):
                try:
                    async with asyncio.timeout(8):
                        await stop_known_task(worker, book, task)
                except Exception:
                    import logging
                    logging.getLogger('mirror.public_tasks').warning('maintenance stop unconfirmed')
            if task['kind'] == 'upload':
                files = task.get('file_ids', [])
                if not files or not all(scoped.owns(f, task['seat']) for f in files):
                    continue
                if key not in snapshots:
                    state.update(next=time.monotonic() + 90, last=resource(task))
                    async with asyncio.timeout(20):
                        snapshots[key] = [await read_upload_metadata(worker, f) for f in files]
                    state['failures'] = 0
                metadata = snapshots[key]
                if upload_finished(book, task, metadata):
                    TaskClient(sync).finish(task['lease_id'], task['task_id'], 'completed')
                continue
            if task['kind'] == 'research' and not any(r['conversation'] == task['conversation_id'] and r['tool'] == task['tool_id']
                       for r in scoped.research_relations(task['seat'])):
                continue
            reader = read_research_history if task['kind'] == 'research' else read_chat_history
            if key not in snapshots:
                state.update(next=time.monotonic() + 90, last=resource(task))
                snapshots[key] = await asyncio.wait_for(reader(worker, task['conversation_id']), 20)
                state['failures'] = 0
            history = snapshots[key]
            if task['kind'] == 'research' and research_cancelled(book, task, history):
                TaskClient(sync).finish(task['lease_id'], task['task_id'], 'cancelled')
                continue
            finished = (research_finished(book, task, history) if task['kind'] == 'research'
                        else chat_finished(book, task, history))
            if finished:
                TaskClient(sync).finish(task['lease_id'], task['task_id'], 'completed')
        except Exception as exc:
            import logging
            log = logging.getLogger('mirror.public_tasks')
            if isinstance(exc, RecoveryUnavailable):
                if exc.status == 429:
                    state['failures'] = min(5, state['failures'] + 1)
                    delay = min(900, max(90, 60 * 2 ** (state['failures'] - 1), exc.retry_after or 0))
                    state['next'] = time.monotonic() + delay
                log.warning('public task observation unavailable: status=%s retry_after=%s',
                            exc.status, exc.retry_after)
            else:
                log.warning('public task observation unavailable: %s', type(exc).__name__)
        finally:
            current.reset(context)
            await resources.close()
            if recovery:
                await recovery.gate.aclose()


async def reconcile_loop(pool):
    import logging
    log = logging.getLogger('mirror.public_tasks')
    while True:
        try:
            await reconcile_once(pool)
        except Exception as exc:
            # No upstream body, URL, identity or credential in diagnostics.
            log.warning('public task reconciliation unavailable: %s', type(exc).__name__)
        await asyncio.sleep(30)
