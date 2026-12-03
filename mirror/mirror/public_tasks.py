"""Public work classification and client-independent stream lifetime.

This module deliberately does not infer upstream completion from disconnects.
The durable task protocol is owned by the public site, not the browser.
"""
from __future__ import annotations

import asyncio
import time

from .capabilities import is_upload_processing
from .observability import internal_headers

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
        self.received_bytes = 0
        self.yielded_bytes = 0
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
                self.received_bytes += len(chunk)
                await self._put(chunk)
        except BaseException as exc:
            self.error = exc
        finally:
            try:
                await self.source.aclose()
            except BaseException as exc:
                self.error = self.error or exc
            finally:
                try:
                    if self.on_finished:
                        await self.on_finished()
                except BaseException as exc:
                    self.error = self.error or exc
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
                        chunk = get.result()
                        self.yielded_bytes += len(chunk)
                        yield chunk
                finally:
                    for task in (get, done):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(get, done, return_exceptions=True)
        finally:
            self.disconnected.set()


class Busy(Exception):
    pass


class Denied(Exception):
    """The public site refused this task: the seat or quota has ended.

    The site answers 401/403 with a readable `detail` (expired lease, or the
    last-two-minutes tail rule). That is a normal end of a session, not a
    mirror fault, so it must reach the passenger as a 4xx instead of a 500.
    Ported from public mirror-mvp public_tasks.py:113-125.
    """
    def __init__(self, detail, status_code):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


async def track(source, *, kind, status, finish, observe=None, observe_chat=None, progress=None, on_end=None):
    completion = Completion()
    clean_end = False
    last_chat = None
    try:
        async for chunk in source:
            if kind != 'upload':
                completion.feed(bytes(chunk), progress=progress)
                if completion.chat and completion.chat != last_chat and observe_chat:
                    observe_chat(*completion.chat)
                    last_chat = completion.chat
                if completion.research and observe:
                    observe(*completion.research)
                    observe = None
            yield chunk
        clean_end = True
    finally:
        try:
            await source.aclose()
            if status >= 400:
                finish('failed')
            elif clean_end and kind != 'research' and not completion.research and (kind == 'upload' or completion.turn_complete):
                finish('completed')
        finally:
            if on_end:
                on_end('failed' if status >= 400 or completion.failed else
                       'completed' if clean_end and completion.turn_complete and not completion.research else 'checking')
        # A reset is not proof of termination. Persisted work needs reconciliation.


class TaskClient:
    def __init__(self, sync):
        self.sync = sync

    async def start(self, who, task_id, task_kind):
        from curl_cffi.requests import AsyncSession
        async with AsyncSession() as client:
            answer = await client.post(self.sync._origin + '/internal/tasks/start',
                headers=internal_headers(self.sync._key), timeout=3,
                json=dict(grant_id=who.grant_id, account_id=who.account_id,
                          seat=who.seat, binding_id=who.binding_id,
                          task_id=task_id, kind=task_kind, continuation=getattr(self, 'continuation', False)))
        if answer.status_code == 503 and answer.json().get('error') == 'deployment_draining':
            raise Draining()
        if answer.status_code == 409:
            raise Busy()
        if answer.status_code in (401, 403):
            # 401/403 是"这个席位结束了"，不是镜像故障。抛成 500 会让用户
            # 看到"发送失败"，而不是"回到公益目录重新进入"。
            try:
                detail = answer.json().get('detail', '')
            except (ValueError, TypeError, AttributeError):
                detail = ''
            raise Denied(detail or '席位或额度已结束，请返回公益目录重新进入。', answer.status_code)
        if answer.status_code != 200:
            raise RuntimeError('Public task admission unavailable')
        return answer.json()['lease_id']

    async def interrupted(self, lease_id, task_id="", worker=None, book=None):
        from curl_cffi.requests import AsyncSession
        async with AsyncSession() as client:
            answer=await client.get(self.sync._origin+'/internal/tasks/control',params={'lease_id':lease_id,'task_id':task_id},headers=internal_headers(self.sync._key),timeout=3)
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
        self.failed = False
        self.final = False
        self.message_state = {}
        self.delta_path = ''
        self.delta_operation = 'add'

    def delta(self, event, progress=None):
        # Observed v1 encoding inherits omitted path/operation between events.
        path = event.get('p', self.delta_path)
        operation = event.get('o', self.delta_operation)
        self.delta_path, self.delta_operation = path, operation
        value = event.get('v')
        if operation == 'patch' and path == '' and isinstance(value, list):
            for patch in value:
                if isinstance(patch, dict):
                    self.apply_delta(patch.get('p'), patch.get('o'), patch.get('v'), progress)
        else:
            self.apply_delta(path, operation, value, progress)

    def apply_delta(self, path, operation, value, progress):
        if not isinstance(path, str):
            self.message_state = {}
            return
        if path.startswith('/message/content/') and operation in ('append', 'replace', 'add') and value and progress:
            progress({'delta': value, 'at': time.monotonic_ns()})
        fields = {'/message/status': 'status', '/message/end_turn': 'end_turn',
                  '/message/recipient': 'recipient'}
        if path in fields and self.message_state:
            self.message_state[fields[path]] = value if operation in ('replace', 'add') else None
        if path in ('/message', '/message/id', '/message/author', '/message/author/role'):
            # Message identity changes require a complete trusted creation.
            self.message_state = {}

    @property
    def turn_complete(self):
        return self.done and self.final and not self.failed

    def feed(self, chunk, progress=None):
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
                    if 'v' in event:
                        self.delta(event, progress)
                    if ('message' not in event and isinstance(event.get('v'), dict)
                            and self.delta_path == '' and self.delta_operation == 'add'):
                        event = event['v']
                    if event.get('error') or event.get('type') == 'error':
                        self.failed = True
                    message = research.obj(event.get('message'))
                    if message:
                        # A later tool/analysis message invalidates a prior final.
                        # Unknown incremental shapes require history reconciliation.
                        self.message_state = {key: message.get(key) for key in ('status', 'end_turn', 'recipient')}
                        self.message_state['role'] = research.obj(message.get('author')).get('role')
                    self.final = bool(
                        self.message_state.get('role') == 'assistant'
                        and self.message_state.get('recipient') in (None, 'all')
                        and self.message_state.get('end_turn') is True
                        and self.message_state.get('status') == 'finished_successfully'
                    )
                    if progress:
                        if research.obj(message.get('author')).get('role') in ('assistant','tool') and message.get('content'):
                            progress(message['content'])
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
                headers=internal_headers(pool._sync._key), timeout=1)
        if answer.status_code != 200:
            return
        for task in answer.json()['tasks']:
            if (task['kind'] == 'chat' and task['account_id'] == who.account_id
                    and task['seat'] == who.seat and task['binding_id'] == who.binding_id
                    and task['conversation_id'] == conversation
                    and chat_finished(book, task, history)):
                TaskClient(pool._sync).finish(task['lease_id'], task['task_id'], 'completed')
                from . import task_status
                task_status.update(pool, task['task_id'], state='completed')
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
                    for f, m in zip(files, metadata, strict=False)))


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
    from . import history_budget, history_cooldown
    from . import observability as obs
    gate = worker.gate
    history = path.startswith(('conversation/', 'conversations/'))
    release = None
    if history:
        wait = history_cooldown.remaining(gate)
        if wait:
            obs.emit('health', 'health.skip', status=429,
                     detail='history reader recovery; reason upstream_cooldown')
            raise RecoveryUnavailable(429, wait)
        release = await history_budget.get(gate).try_recovery()
        if release is None:
            obs.emit('health', 'health.skip', status=503,
                     detail='history reader recovery; reason foreground_budget')
            raise RecoveryUnavailable(503, 1)
    try:
        token = await gate.access_token()
        origin = gate.settings.upstream_origin
        headers = gate.outbound_headers({'accept': 'application/json'}, 'GET', origin,
                                        authorization=f'Bearer {token}' if token else None)
        if history and history_cooldown.remaining(gate):
            raise RecoveryUnavailable(429, history_cooldown.remaining(gate))
        obs.emit('upstream', 'upstream.request', path=obs.route_template('/backend-api/'+path),
                 method='GET', detail='history reader recovery; budget shared_inflight' if history else 'reader recovery; resource file')
        upstream = await gate.open(method='GET', url=f'{origin}/backend-api/{path}',
                                   headers=headers, body=b'', learn=False)
        try:
            if upstream.status != 200:
                if history and upstream.status == 429:
                    history_cooldown.observe(gate, upstream.header('retry-after'))
                raise RecoveryUnavailable(upstream.status, _recovery_retry(upstream.header('retry-after')))
            import json

            from .app import _read_bounded
            return json.loads(await _read_bounded(upstream))
        finally:
            await upstream.close()
    finally:
        if release:
            release()


async def stop_known_task(worker, book, task):
    """Attempt only the captured owned task; a successful POST is not terminal proof."""
    import json

    from . import research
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
    from types import SimpleNamespace

    from curl_cffi.requests import AsyncSession

    from .accounts import Account, settings_for
    from .upstream import Gate
    async with AsyncSession() as client:
        response = await client.get(pool._sync._origin+'/internal/tasks/recovery-credentials',
            params={key:task[key] for key in ('account_id','lease_id','task_id')},
            headers=internal_headers(pool._sync._key), timeout=3)
    if response.status_code != 200:
        return None
    gate = Gate(settings_for(pool.template, Account.from_json(response.json())))
    from . import history_budget
    history_budget.bind(pool, gate, task['account_id'])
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
                headers=internal_headers(sync._key), params=params, timeout=3)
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
    # A live producer already has the authoritative stream. Poll only after its
    # actual resource owner is gone; heartbeats do not make history reads useful.
    executing = getattr(pool, '_task_executions', {})
    tasks = [task for task in tasks if task['task_id'] not in executing]
    # Recovery keeps its conservative one-resource/90s cadence; this is a
    # local scheduling choice, not a documented upstream per-minute quota.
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
        if task.get('read_paused'):
            continue
        if task['kind'] not in ('research', 'chat', 'upload'):
            continue
        account = task['account_id']
        state = states.setdefault(account, {'next': 0, 'failures': 0})
        key = (account, resource(task))
        if key not in snapshots and time.monotonic() < state['next']:
            continue
        resources = Resources()
        context = current.set(resources)
        from . import observability as obs
        trace = obs.CURRENT.set(obs.Context(sink=getattr(pool, '_event_reporter', None),
            account=account, seat=task['seat'], origin_class='recovery'))
        recovery = None
        try:
            if task.get('release_reason') == 'admin_maintenance':
                recovery = await maintenance_worker(pool, task)
                worker = recovery
            else:
                worker = await pool.worker(task['account_id'])
            if worker is None:
                recovery_evidence(sync, task, 'account_unavailable')
                continue
            book = pool.ledger(task['account_id'])
            scoped = book.scoped(task['seat'], task['binding_id'])
            if task['kind'] in ('chat', 'research') and not scoped.owns(task.get('conversation_id', ''), task['seat']):
                recovery_evidence(sync, task, 'ownership_unavailable')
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
            from .task_execution import history_progress
            fingerprint = history_progress(task, history)
            recovery_evidence(sync, task, 'progress' if fingerprint else 'unproven', fingerprint)
            if task['kind'] == 'research' and research_cancelled(book, task, history):
                TaskClient(sync).finish(task['lease_id'], task['task_id'], 'cancelled')
                continue
            finished = (research_finished(book, task, history) if task['kind'] == 'research'
                        else chat_finished(book, task, history))
            if finished:
                TaskClient(sync).finish(task['lease_id'], task['task_id'], 'completed')
                from . import task_status
                task_status.update(pool, task['task_id'], state='completed')
        except Exception as exc:
            import logging
            log = logging.getLogger('mirror.public_tasks')
            if isinstance(exc, RecoveryUnavailable):
                reason = {404:'not_found',401:'auth_unavailable',403:'auth_unavailable',429:'rate_limited'}.get(exc.status,'network_unavailable')
                recovery_evidence(sync, task, reason)
                if exc.status in (401,403):
                    state['next'] = time.monotonic() + 900
                if exc.status == 429:
                    state['failures'] = min(5, state['failures'] + 1)
                    delay = min(900, max(90, 60 * 2 ** (state['failures'] - 1), exc.retry_after or 0))
                    state['next'] = time.monotonic() + delay
                log.warning('public task observation unavailable: status=%s retry_after=%s',
                            exc.status, exc.retry_after)
            else:
                recovery_evidence(sync, task, 'network_unavailable')
                log.warning('public task observation unavailable: %s', type(exc).__name__)
        finally:
            obs.CURRENT.reset(trace)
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


def recovery_evidence(sync, task, reason, progress_key=''):
    if not task.get('recovery_enrolled'):return
    sync._put('tasks/recovery-evidence', dict(task_id=task['task_id'],
        lease_id=task['lease_id'],reason=reason,progress_key=progress_key))


class Draining(Exception):
    """Explicit maintenance refusal; never retry or dispatch upstream."""
