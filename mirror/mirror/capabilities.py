"""Explicit, opt-in capability contracts. No prefix grants or account-wide scopes.

Additional public capabilities always use the credential-free Gate. Object
capabilities are GET/HEAD only and require an owned conversation in the route.
Unknown schemas, methods and origins fail closed before creating a worker.
"""
import json
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from . import generated_files


class Codec(StrEnum):
    BYTES = 'bytes'
    JSON = 'json'
    HTML = 'html'
    TEXT = 'text'
    SSE = 'sse'
    NONE = 'none'


def application(origin, path):
    """Derive app identity from the routed origin and exact resource family."""
    if origin == 'sandbox':
        return 'deep-research'
    match = re.fullmatch(r'backend-api/apps/([A-Za-z0-9_-]+)/[^/]+', path)
    return match[1] if match else 'chat'


@dataclass(frozen=True)
class PublicFamily:
    """An entire public upstream application, declared once by routed origin.

    The deep research widget is one application, not a set of unrelated
    resource paths: it is served at `<label>.<our host>` and at `/sandbox`, the
    host never receives a seat cookie, and no account authorization exists
    there. Declaring the family by origin is the typed form of the sandbox
    catch-all; it is deliberately not a path prefix grant, because nothing
    routed to another origin can match it.
    """
    origin: str
    app: str


PUBLIC_FAMILIES = (
    PublicFamily('sandbox', 'deep-research'),
)


def public_family(origin):
    """The public application that owns `origin`, or None (fail closed)."""
    return next((f for f in PUBLIC_FAMILIES if f.origin == origin), None)


@dataclass(frozen=True)
class Capability:
    origin: str
    app: str
    method: str
    route: str
    resource_scope: str
    response_codec: str
    query_keys: tuple = ()
    body_schema: dict | None = None

    def __post_init__(self):
        Codec(self.response_codec)
        if self.origin not in ('chat','sandbox') or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}',self.app):
            raise ValueError('capability_origin_app')
        if self.method not in ('GET','HEAD','POST') or self.resource_scope not in ('public','conversation'):
            raise ValueError('capability_scope_method')
        if not re.fullmatch(r'[a-zA-Z0-9_/{}.\-]{1,240}',self.route) or self.route.startswith('/') or '..' in self.route:
            raise ValueError('capability_route')
        if self.resource_scope == 'conversation':
            if self.origin != 'chat' or self.method not in ('GET','HEAD') or self.route.count('{conversation_id}') != 1:
                raise ValueError('capability_object_required')
        if '{' in self.route.replace('{conversation_id}', '') or '}' in self.route.replace('{conversation_id}', ''):
            raise ValueError('capability_route')
        if self.resource_scope == 'public' and '{' in self.route:
            raise ValueError('public_requires_exact_route')
        if any(not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}',k) for k in self.query_keys):
            raise ValueError('capability_query')
        if any(v not in ('string','integer','boolean') for v in (self.body_schema or {}).values()):
            raise ValueError('capability_schema')

    def match(self, origin, method, path):
        pattern = re.escape(self.route).replace(re.escape('{conversation_id}'),r'(?P<conversation_id>[A-Za-z0-9_-]{1,128})')
        return re.fullmatch(pattern,path) if (origin,method,application(origin,path))==(self.origin,self.method,self.app) else None

    def authorize(self, match, query, body, book=None, seat=None):
        if set(query) - set(self.query_keys) or any(len(query.getlist(k))!=1 for k in query):
            return False
        try:
            value = json.loads(body) if body else {}
        except (ValueError, UnicodeError):
            return False
        schema = self.body_schema or {}
        types = {'string':str, 'integer':int, 'boolean':bool}
        if not isinstance(value,dict) or set(value)!=set(schema) or any(type(value[k]) is not types[t] for k,t in schema.items()):
            return False
        return self.resource_scope=='public' or bool(book and book.owns(match['conversation_id'],seat))


def parse(values):
    result = tuple(v if isinstance(v,Capability) else Capability(**v) for v in values)
    keys = [(v.origin,v.method,v.route) for v in result]
    if len(keys)!=len(set(keys)):
        raise ValueError('duplicate_capability')
    return result


def load(path):
    if not path:
        return ()
    document = json.loads(Path(path).read_text())
    if set(document) != {'version','capabilities'} or document['version'] != 1:
        raise ValueError('capability_version')
    return parse(document['capabilities'])


def lookup(values, origin, method, path):
    values = tuple(v if isinstance(v, Capability) else Capability(**v) for v in (values or ()))
    matches = [(c, m) for c in values if (m := c.match(origin,method,path))]
    if len(matches)>1:
        raise ValueError('ambiguous_capability')
    return matches[0] if matches else (None,None)


def is_upload_processing(path: str) -> bool:
    return path == 'backend-api/files/process_upload_stream' or bool(re.fullmatch(
        r'backend-api/files/upload_reservations/[A-Za-z0-9_-]{1,128}/claim_and_finish', path))


def response_plan(path, method, status, content_type, *, public=False, sandbox=False, capability=None):
    if method=='HEAD' or status in (204,304) or 100<=status<200:
        return Codec.NONE
    if capability:
        return Codec(capability.response_codec)
    mime = content_type.split(';', 1)[0].strip().lower()
    if (method == 'GET' and status in (200, 206)
            and generated_files.EXECUTOR_FILE.fullmatch(path)
            and mime in generated_files.EXECUTOR_ARCHIVE_TYPES):
        return Codec.BYTES
    if path.startswith('backend-api/estuary/'):
        # Attachment thumbnails and previews: PNG/JPEG/PDF bytes, measured
        # 2026-10-18. They are a JSON route by prefix and a binary body in fact;
        # decoding one is a 502 in the bubble ("图片加载失败").
        return Codec.BYTES
    if re.fullmatch(r'backend-api/files/download/file_[A-Za-z0-9_-]+',path) and method in ('GET','HEAD') and status in (200,206):
        # This endpoint can return a signed download descriptor rather than
        # bytes. Its URLs still need rewriting and credentials need screening.
        if mime=='application/json' or mime.endswith('+json'):
            return Codec.JSON
        return Codec.BYTES
    if path=='backend-api/f/conversation' and 'text/event-stream' in content_type and status<400:
        return Codec.SSE
    if path=='backend-api/f/conversation/resume' and method=='POST' and status<400 and 'text/event-stream' in content_type:
        # Observed reconnect response is SSE. Keep the exact route/method gate;
        # ownership checks and credential screening still run in the proxy.
        return Codec.SSE
    if is_upload_processing(path) and method=='POST' and 'text/event-stream' in content_type and status < 400:
        # Upload processing uses a streaming contract; production also sends
        # JSON lines under this MIME. Its exact route opts in at the screener.
        # Other private JSON routes cannot change codec through MIME alone.
        return Codec.SSE
    if public or sandbox:
        # MIME may distinguish text only inside an already public contract.
        if 'text/html' in content_type: return Codec.HTML
        if 'json' in content_type: return Codec.JSON
        if content_type.startswith('text/') or 'javascript' in content_type: return Codec.TEXT
        return Codec.BYTES
    if path.startswith(('backend-api/','api/')):
        return Codec.JSON
    # These admitted static icons are not PUBLIC_ASSETS, so they reach this
    # branch with a seat. Preserve their binary entity instead of UTF-8 decoding
    # it; do not let an arbitrary image MIME exempt private API screening.
    if method == 'GET' and status in (200, 206) and (
        (path == 'favicon.ico' and mime in ('image/x-icon', 'image/vnd.microsoft.icon'))
        or (re.fullmatch(r'images/ecosystem/apps/[A-Za-z0-9_-]+/icon(?:_dark)?\.png', path)
            and mime == 'image/png')
    ):
        return Codec.BYTES
    if 'text/html' in content_type: return Codec.HTML
    return Codec.TEXT
