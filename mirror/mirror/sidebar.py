"""Commercial sidebar projection over explicitly owned conversations only."""
import math
import re
from urllib.parse import parse_qsl

CID = re.compile(r'[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}')
DETAIL = re.compile(r'backend-api/conversations?/(' + CID.pattern + r')')
FLAGS = {'expand': 'false', 'hide_snorlax': 'false', 'is_archived': 'false',
         'is_starred': 'false', 'order': 'updated'}


def query(raw):
    pairs = parse_qsl(raw, keep_blank_values=True)
    params = dict(pairs)
    if (len(pairs) != len(params)
            or set(params) - (FLAGS.keys() | {'offset', 'limit', 'exclude_conversation_origin'})
            or any(params.get(k, v) != v for k, v in FLAGS.items())
            or params.get('exclude_conversation_origin') not in (None, 'tpp')):
        return None
    offset, limit = params.get('offset', '0'), params.get('limit', '28')
    if not re.fullmatch(r'[0-9]{1,9}', offset) or not re.fullmatch(r'[0-9]{1,3}', limit):
        return None
    if not 1 <= int(limit) <= 100:
        return None
    return int(offset), int(limit), 'exclude_conversation_origin' in params


def title_of(item):
    title = item.get('title')
    return title.strip()[:512] if isinstance(title, str) else ''


def meta(item):
    row = {}
    title = title_of(item)
    if title:
        row['title'] = title
    for k in ('update_time', 'create_time'):
        v = item.get(k)
        if type(v) in (int, float) and 0 <= v < 10**12 and math.isfinite(v):
            row[k] = v
    if item.get('conversation_origin') in ('tpp', 'chat', None) and 'conversation_origin' in item:
        row['conversation_origin'] = item['conversation_origin']
    return row


def mutation(path, method, body):
    m = re.fullmatch(r'backend-api/conversation/(?:id/)?([a-fA-F0-9-]{36})', path)
    if not m or not CID.fullmatch(m[1]):
        return None
    if method == 'DELETE':
        return m[1], {'is_visible': False}
    if method == 'PATCH' and isinstance(body, dict):
        row = {k: body[k] for k in ('is_visible', 'is_archived') if type(body.get(k)) is bool}
        row.update(meta({'title': body.get('title')}))
        if row:
            return m[1], row
    return None


def page(rows, spec):
    offset, limit, chat_only = spec
    available = [(cid, row) for cid, row in rows
                 if row.get('is_visible', True) and not row.get('is_archived', False)
                 and not row.get('detail_missing', False)
                 and title_of(row)
                 and not (chat_only and row.get('conversation_origin') == 'tpp')]
    # Sorting is independent of which upstream account page just returned.
    available.sort(key=lambda item: item[1].get('update_time', item[1].get('create_time', -1)), reverse=True)
    items = []
    for cid, row in available[offset:offset + limit]:
        item = {k: row[k] for k in ('update_time', 'create_time', 'conversation_origin') if k in row}
        item.update(id=cid, title=title_of(row))
        items.append(item)
    return {'items':items,'total':len(available),'offset':offset,'limit':limit,
            'has_missing_conversations':False}
