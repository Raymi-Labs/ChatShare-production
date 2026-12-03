"""Research capabilities bound to a trusted tool creation and a live seat lease.

Only the observed MCP schema is accepted. History can add a report to an
existing invocation; it cannot create an invocation. Unknown wire shapes fail
closed. Account-wide pubsub stays disabled. `subscribe` is allowed only as the
empty-argument call bound to a proven relation, and the events it leads to
arrive on the realtime relay, where the per-seat downstream filter applies.
"""
import json
import logging
import os
import re

APP = 'connectors://connector_openai_deep_research'
CONTROL = 'backend-api/ecosystem/call_mcp'
REPORTS = 'backend-api/my/recent/deep_research_reports'
ID = re.compile(r'^[A-Za-z0-9_-]{1,128}$')
structure_log = logging.getLogger('mirror.research.structure')


def shape_type(value):
    return {dict: 'dict', list: 'list', str: 'string', type(None): 'null',
            bool: 'bool', int: 'number', float: 'number'}.get(type(value), 'other')


def creation_shape(message, shape, owned, recorded):
    """Fixed schema only: no input key names, identifiers, text, paths or values."""
    meta = obj(message.get('metadata'))
    sdk_value = meta.get('chatgpt_sdk')
    sdk = obj(sdk_value)
    response = sdk.get('tool_response_metadata')
    session = obj(response).get('async_task_conversation_id')
    content = obj(message.get('content'))
    content_session = obj(content.get('text')).get('session_id')
    role = obj(message.get('author')).get('role') == 'tool'
    finished = message.get('status') == 'finished_successfully'
    sid, cid = identifier(session), identifier(content_session)
    conflict = bool(sid and cid and session != content_session)
    has_session = bool(sid or cid)
    why = ('role' if not role else 'status' if not finished else
           'message_id' if not identifier(message.get('id')) else
           'session_metadata' if not has_session else
           'session_mismatch' if conflict else 'ownership' if not owned else
           'record_rejected' if not recorded else 'recorded')
    ct = content.get('content_type')
    return {'shape': shape, 'm': shape_type(message.get('metadata')),
            'sdk': shape_type(sdk_value), 'r': shape_type(response),
            't': shape_type(content.get('text')),
            'ct': ct if ct in ('text', 'code') else 'other',
            'sid': sid, 'cid': cid, 'match': bool(has_session and not conflict),
            'owned': bool(owned), 'recorded': bool(recorded), 'why': why}


def obj(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def identifier(value):
    return isinstance(value, str) and bool(ID.fullmatch(value))


def foreign_research_schema(query, body):
    """Research references have one validated control schema, never ad-hoc routes."""
    fields = {'research_session_id','tool_message_id','report_message_id','report_id'}
    def contains(value):
        if isinstance(value,dict):
            return bool(fields & value.keys()) or any(contains(v) for v in value.values() if isinstance(v,(dict,list)))
        return isinstance(value,list) and any(contains(v) for v in value)
    if fields & set(query):
        return True
    try:
        return contains(json.loads(body)) if body else False
    except (ValueError,UnicodeError):
        return False  # Normal route codec validation remains responsible.


def invocation(message):
    message = obj(message)
    meta = obj(message.get('metadata'))
    sdk = obj(meta.get('chatgpt_sdk'))
    uri = obj(meta.get('invoked_resource')).get('resource_uri')
    sdk_session = obj(sdk.get('tool_response_metadata')).get('async_task_conversation_id')
    content_session = obj(obj(message.get('content')).get('text')).get('session_id')
    # 2026-11-21 的结构日志（`MIRROR_RESEARCH_STRUCTURE=1`）：
    #   {"role":"tool","sid":false,"cid":true,"match":false,"why":"session_metadata"}
    # 上游这个 build 不再携带 `async_task_conversation_id`，只留
    # `content.text.session_id`。旧解析器要求两者都存在且相等，于是 launcher
    # 永远认不出来 —— 关系没建立 → `call_mcp` 被自己的白名单拒 → 组件停在
    # 13.5MB 文档里的那个转圈。
    #
    # 两边都在时仍然要求一致（那是免费的交叉校验）；只有一侧时用存在的那一侧。
    # 消息本身已经足够具体：tool 角色 + finished_successfully + message id 有效 +
    # `invoked_resource` 指向深研究应用。
    if identifier(sdk_session) and identifier(content_session) and sdk_session != content_session:
        return None
    session = sdk_session if identifier(sdk_session) else content_session
    if (obj(message.get('author')).get('role') != 'tool'
            or message.get('status') != 'finished_successfully'
            or uri not in (APP, '/connector_openai_deep_research/start')
            or not identifier(message.get('id')) or not identifier(session)):
        return None
    return message['id'], session, sdk


def valid_control_params(params):
    """Only observed optional launcher metadata; never an ownership source."""
    required = {'name', 'arguments'}
    if (not required <= set(params) <= required | {'_meta'}
            or not isinstance(params['arguments'], dict)):
        return False
    if '_meta' not in params:
        return True
    meta = params['_meta']
    return (isinstance(meta, dict)
            and set(meta) == {'openai/action_name', 'openai/connector_id'}
            and isinstance(meta['openai/action_name'], str)
            and isinstance(meta['openai/connector_id'], str)
            and meta['openai/action_name'] == params['name']
            and meta['openai/connector_id'] == 'connector_openai_deep_research')


def authorize(book, seat, path, method, query, body):
    """Called before Pool.worker (which can prime/refresh upstream)."""
    if path == REPORTS:
        return bool(book.research_relations(seat)) and method in ('GET', 'HEAD') and set(query) <= {'limit', 'offset'}
    if path != CONTROL:
        if foreign_research_schema(query, body):
            return False
        # Any *other* route that names the research application is an
        # unclassified research surface and stays closed. Everything else under
        # `my/recent/` and `ecosystem/` is ordinary plan surface (the widget
        # helpers, image lists) and keeps the policy it already had: a blanket
        # prefix denial here took working deep research children down with it.
        if path.startswith(('backend-api/my/recent/deep_research',
                            'backend-api/ecosystem/call_mcp')):
            return False
        return True
    if method != 'POST' or query:
        return False
    data = obj(body.decode('utf-8', 'strict')) if body else {}
    required = {'app_uri', 'method', 'params', 'conversation_id', 'message_id'}
    if not required <= set(data) <= required | {'launcher_host'}:
        return False
    # The current ChatGPT launcher adds this enum, not an arbitrary URL/host.
    # It is metadata only and never substitutes for the relation checks below.
    if ('launcher_host' in data
            and (not isinstance(data['launcher_host'], str)
                 or data['launcher_host'] != 'chatgpt')):
        return False
    if data['app_uri'] != APP or data['method'] != 'tools/call':
        return False
    params = obj(data['params'])
    if not valid_control_params(params):
        return False
    name, args = params['name'], params['arguments']
    relations = book.research_relations(seat)
    relation = next((r for r in relations if r['conversation'] == data['conversation_id']
                     and r['tool'] == data['message_id']), None)
    if relation is None:
        return False
    if name in ('get_state', 'skip_sleep', 'pause', 'stop'):
        return args == {'session_id': relation['session']}
    if name == 'subscribe':
        # Measured 2026-09-17: `{name:"subscribe", arguments:{}}`, bound to the
        # same parent/tool relation as `get_state`. The response is an ordinary
        # JSON document whose only extra is `meta.websocket_url`; the events
        # themselves travel over that account-level socket, which this mirror
        # already relays under the per-seat downstream filter (`_ws_keep`).
        # Keeping the arguments exactly empty is what stops this from becoming
        # a general account-wide subscription: a client cannot name a session,
        # a topic or a filter here.
        return args == {}
    if name == 'export':
        # An omitted report ID is ambiguous when a session has multiple reports.
        return (set(args) == {'session_id', 'report_message_id', 'export_type'}
                and args['session_id'] == relation['session']
                and args['report_message_id'] in relation['reports']
                and args['export_type'] in ('pdf', 'docx'))
    return False


class CreationScanner:
    def __init__(self, book, seat):
        self.book, self.seat, self.pending = book, seat, b''
        self.diagnostics = os.environ.get('MIRROR_RESEARCH_STRUCTURE') == '1'
        self.diagnostic_count = 0

    def feed(self, chunk):
        self.pending += chunk
        while match := re.search(rb'\r?\n\r?\n', self.pending):
            frame, self.pending = self.pending[:match.start()], self.pending[match.end():]
            data = b'\n'.join(line[5:].lstrip() for line in frame.splitlines() if line.startswith(b'data:'))
            try:
                event = json.loads(data)
            except (ValueError, UnicodeError):
                continue
            event = obj(event)
            shape = 'root'
            # Observed send SSE also wraps a full message in v (with c and
            # optional root-add markers). Do not interpret nested values or
            # partial patches as a trusted invocation.
            if ('message' not in event and isinstance(event.get('v'), dict)
                    and event.get('p', '') == '' and event.get('o', 'add') == 'add'):
                event = event['v']
                shape = 'v'
            parent = event.get('conversation_id')
            found = invocation(event.get('message'))
            recorded = False
            if found and identifier(parent) and self.book.owns(parent, self.seat):
                tool, session, _ = found
                recorded = self.book.record_research(self.seat, parent, tool, session)
                observe_history(self.book, self.seat, {'conversation_id': parent, 'messages': [event['message']]})
            if self.diagnostics and self.diagnostic_count < 4:
                message = obj(event.get('message'))
                uri = obj(obj(message.get('metadata')).get('invoked_resource')).get('resource_uri')
                if uri in (APP, '/connector_openai_deep_research/start'):
                    self.diagnostic_count += 1
                    owned = identifier(parent) and self.book.owns(parent, self.seat)
                    structure_log.info('%s', json.dumps(creation_shape(
                        message, shape, owned, recorded), separators=(',', ':')))
        if len(self.pending) > 1024 * 1024:
            raise ValueError('research_frame_too_large')


async def observe_stream(source, book, seat):
    scanner = CreationScanner(book, seat)
    async for chunk in source:
        scanner.feed(chunk)
        yield chunk


def observe_history(book, seat, history):
    history = obj(history)
    parent = history.get('conversation_id')
    for message in history.get('messages', []) if isinstance(history.get('messages'), list) else []:
        found = invocation(message)
        if not found:
            continue
        tool, session, sdk = found
        state = obj(sdk.get('widget_state'))
        report = obj(state.get('report_message'))
        if (state.get('status') == 'completed' and identifier(report.get('id'))
                and obj(report.get('author')).get('role') == 'assistant'
                and report.get('status') == 'finished_successfully' and report.get('end_turn') is True):
            book.record_research(seat, parent, tool, session, report=report['id'])


def filter_reports(raw, book, seat):
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get('items'), list):
        raise ValueError('research_list_schema')
    relations = book.research_relations(seat)
    items = []
    for item in data['items']:
        if not isinstance(item, dict):
            raise ValueError('research_list_schema')
        # Return only entries whose complete relationship is already proven;
        # the list itself is never an ownership source. Unknown shape omitted.
        if any(item.get('conversation_id') == r['conversation']
               and item.get('report_message_id') in r['reports']
               and item.get('session_id', r['session']) == r['session']
               and item.get('tool_message_id', r['tool']) == r['tool'] for r in relations):
            items.append(item)
    return json.dumps({'items': items, 'total': len(items)}, ensure_ascii=False).encode()
