"""Exact normal-list projection, only from a complete screened account source.

No ownership decisions or storage here. Native pagination precedes seat filtering.
Unknown query shapes and incomplete sources must keep their native path.
"""
from dataclasses import dataclass
import json
from urllib.parse import parse_qsl, urlencode


_FLAGS = {'expand': 'false', 'hide_snorlax': 'false', 'is_archived': 'false',
          'is_starred': 'false', 'order': 'updated'}


@dataclass(frozen=True)
class Query:
    offset: int
    limit: int
    normal: bool

    def source_query(self) -> str:
        return urlencode({**_FLAGS, 'limit': self.limit, 'offset': 0})


def query(raw: str) -> Query | None:
    pairs = parse_qsl(raw, keep_blank_values=True)
    params = dict(pairs)
    if len(params) != len(pairs):
        return None
    normal = params.pop('exclude_conversation_origin', None)
    if normal not in (None, 'tpp') or set(params) != set(_FLAGS) | {'offset', 'limit'}:
        return None
    if any(params[k] != v for k, v in _FLAGS.items()):
        return None
    if any(not params[k].isascii() or not params[k].isdigit() for k in ('offset', 'limit')):
        return None
    try:
        offset, limit = int(params['offset']), int(params['limit'])
    except ValueError:
        return None
    return Query(offset, limit, normal == 'tpp') if limit > 0 else None


def normal_page(raw: bytes, target: Query) -> bytes | None:
    """Proof and projection use RAW rows/total, never the browser's seat list."""
    try:
        doc = json.loads(raw)
    except (ValueError, UnicodeError):
        return None
    if not isinstance(doc, dict) or not target.normal:
        return None
    if set(doc) - {'items', 'total', 'limit', 'offset', 'has_missing_conversations'}:
        return None
    rows = doc.get('items')
    if not isinstance(rows, list):
        return None
    if any(type(doc.get(k)) is not int for k in ('offset', 'limit', 'total')):
        return None
    if (doc['offset'] != 0 or doc['total'] != len(rows) or doc['limit'] < len(rows)
            or doc['limit'] <= 0 or doc.get('has_missing_conversations', False) is not False):
        return None
    ids = set()
    normal = []
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get('id'), str)
                or not row['id'] or row['id'] in ids or 'conversation_origin' not in row
                or row['conversation_origin'] not in (None, 'chat', 'tpp')):
            return None
        ids.add(row['id'])
        if row['conversation_origin'] != 'tpp':
            normal.append(row)
    return json.dumps({**doc, 'items': normal[target.offset:target.offset + target.limit],
                       'total': len(normal), 'offset': target.offset, 'limit': target.limit},
                      separators=(',', ':'), ensure_ascii=False).encode()
