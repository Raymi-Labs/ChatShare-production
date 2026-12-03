"""Operator-only, bounded verification of a single generated PPTX."""

import asyncio
import hmac
import io
import json
import re
import secrets
import time
import zipfile
import zlib
from dataclasses import dataclass
from urllib.parse import unquote, urlencode, urljoin, urlsplit
from xml.etree import ElementTree

from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse

from . import generated_files, seats
from . import observability as obs

VERIFY = '/internal/support-download/verify'
TTL = 30
MAX_FILE = 32 * 1024 * 1024
REF = re.compile(r'[A-Za-z0-9_-]{1,128}')
SLIDE = re.compile(r'ppt/slides/slide[1-9][0-9]*\.xml')
PRIVATE = {'cache-control': 'no-store', 'referrer-policy': 'no-referrer'}


@dataclass(frozen=True)
class Grant:
    who: seats.Pass
    lease_id: str
    expires: float
    conversation: str
    message: str | None
    filename: str


class Failed(Exception):
    def __init__(self, stage, status):
        self.stage = stage
        self.status = status


def reply(status_code, **fields):
    return JSONResponse(fields, status_code, headers=PRIVATE)


async def bounded_json(request):
    if request.headers.get('content-type', '').split(';', 1)[0] != 'application/json':
        return None
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 4096:
            return None
        data.extend(chunk)
    try:
        value = json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def target_fields(value):
    required = {'account_id', 'seat', 'case_id', 'conversation', 'filename'}
    if value is None or set(value) not in (required, required | {'message'}):
        return False
    conversation, filename = value['conversation'], value['filename']
    message = value.get('message')
    return (all(isinstance(value[k], str) for k in required)
            and re.fullmatch(r'[A-Za-z0-9_-]{1,64}', value['account_id'])
            and re.fullmatch(r'pb-[1-9][0-9]{0,17}', value['seat'])
            and re.fullmatch(r'[A-Za-z0-9_-]{1,64}', value['case_id'])
            and REF.fullmatch(conversation)
            and ('message' not in value or (isinstance(message, str) and REF.fullmatch(message)))
            and isinstance(filename, str) and 5 < len(filename) <= 200
            and filename.lower().endswith('.pptx')
            and not any(ch in '/\\%?#' or ord(ch) < 32 or ord(ch) == 127
                        or 0xD800 <= ord(ch) <= 0xDFFF for ch in filename))


def matching_message(history, conversation, filename, expected_message=None):
    if not isinstance(history, dict) or history.get('conversation_id') != conversation:
        return None
    mapping = history.get('mapping')
    if not isinstance(mapping, dict):
        return None
    matched = set()
    for node in mapping.values():
        message = node.get('message') if isinstance(node, dict) else None
        if not isinstance(message, dict):
            continue
        ident, author, content = (message.get(k) for k in ('id', 'author', 'content'))
        if (not isinstance(ident, str) or not REF.fullmatch(ident)
                or not isinstance(author, dict) or author.get('role') != 'assistant'
                or not isinstance(content, dict) or not isinstance(content.get('parts'), list)):
            continue
        if expected_message is not None and ident != expected_message:
            continue
        for part in content['parts']:
            if not isinstance(part, str):
                continue
            for encoded in generated_files.SANDBOX_LINK.findall(part):
                path = unquote(encoded)
                if (path.rsplit('/', 1)[-1] == filename
                        and generated_files.sandbox_path_valid(path)):
                    matched.add((ident, path))
    return next(iter(matched)) if len(matched) == 1 else None


def internal_get(request, target, grant):
    """Synthesize a GET for the normal mirror handler without browser headers."""
    origin = urlsplit(request.app.state.support_download_origin)
    scope = {**request.scope, 'method': 'GET', 'scheme': origin.scheme,
             'path': target.path, 'raw_path': target.path.encode('ascii'),
             'query_string': target.query.encode('ascii'), 'state': {'support_download_grant': grant},
             'headers': [(b'host', origin.netloc.encode('ascii'))]}
    async def receive():
        return {'type': 'http.request', 'body': b'', 'more_body': False}
    return Request(scope, receive)


async def collect(response, limit, stage):
    if not isinstance(response, StreamingResponse):
        if len(response.body) > limit:
            raise Failed(stage, 422)
        return response.body
    chunks = bytearray()
    iterator = response.body_iterator
    try:
        async for chunk in iterator:
            if len(chunks) + len(chunk) > limit:
                raise Failed(stage, 422)
            chunks.extend(chunk)
    finally:
        try:
            await iterator.aclose()
        finally:
            await response.resources.close()
    return chunks


def pptx_check(data):
    root_parts = {'[Content_Types].xml': '{http://schemas.openxmlformats.org/package/2006/content-types}Types',
                  '_rels/.rels': '{http://schemas.openxmlformats.org/package/2006/relationships}Relationships',
                  'ppt/presentation.xml': 'presentation'}
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        members = package.infolist()
        names = {entry.filename for entry in members}
        slides = {name for name in names if SLIDE.fullmatch(name)}
        if (len(members) > 2048 or len(names) != len(members) or not slides
                or not root_parts.keys() <= names or sum(e.file_size for e in members) > 128 * 1024 * 1024
                or package.testzip() is not None):
            raise ValueError('invalid presentation package')
        for name in root_parts.keys() | slides:
            if package.getinfo(name).file_size > 4 * 1024 * 1024:
                raise ValueError('presentation XML too large')
            xml = package.read(name)
            # No declarations that could amplify expansion. Also exclude UTF-16/32 NULs.
            if b'\0' in xml or re.search(br'<!\s*(?:DOCTYPE|ENTITY)', xml, re.I):
                raise ValueError('unsupported presentation XML')
            expected = root_parts.get(name, 'sld')
            tag = ElementTree.fromstring(xml).tag
            if expected in ('presentation', 'sld'):
                valid = tag in ('{http://schemas.openxmlformats.org/presentationml/2006/main}' + expected,
                                '{http://purl.oclc.org/ooxml/presentationml/main}' + expected)
            else:
                valid = tag == expected
            if not valid:
                raise ValueError('unexpected presentation XML root')
        return len(slides)


async def verify(request, forward, pool, passes, grant):
    origin = request.app.state.support_download_origin

    async def get(url):
        target = urlsplit(urljoin(origin + '/', url))
        routed = internal_get(request, target, grant)
        return await forward(routed, target.path[1:], pool, passes)

    conversation_url = f'{origin}/backend-api/conversation/{grant.conversation}'
    history = await get(conversation_url)
    raw = await collect(history, 8 * 1024 * 1024, 'history')
    if history.status_code != 200:
        raise Failed('history', history.status_code)
    try:
        reference = matching_message(json.loads(raw), grant.conversation, grant.filename, grant.message)
    except (ValueError, RecursionError):
        reference = None
    if reference is None:
        raise Failed('file_reference', 404)
    message, sandbox_path = reference
    query = urlencode({'message_id': message, 'sandbox_path': sandbox_path,
                       'download_intent': 'true'})
    descriptor = await get(f'{conversation_url}/interpreter/download?{query}')
    descriptor_body = await collect(descriptor, 65536, 'descriptor')
    if descriptor.status_code != 200:
        raise Failed('descriptor', descriptor.status_code)
    try:
        value = json.loads(descriptor_body)
        url = value['download_url'] if value['status'] == 'success' else None
    except (KeyError, TypeError, ValueError, RecursionError):
        url = None
    resource = generated_files.file_resource(url, origin) if isinstance(url, str) and url.isascii() else None
    if resource is None:
        raise Failed('descriptor_target', 502)
    response = await get(url)
    if response.status_code in (301, 302, 303, 307, 308):
        await collect(response, 65536, 'redirect')
        url = response.headers.get('location', '')
        next_resource = generated_files.file_resource(url, origin) if url.isascii() else None
        if not resource.startswith('generated-library:') or not next_resource or next_resource.startswith('generated-library:'):
            raise Failed('redirect_target', 502)
        response = await get(url)
    data = await collect(response, MAX_FILE if response.status_code == 200 else 65536, 'download')
    if response.status_code != 200:
        raise Failed('download', response.status_code)
    try:
        slides = await asyncio.to_thread(pptx_check, data)
    except (ValueError, OSError, RuntimeError, ElementTree.ParseError, zipfile.BadZipFile, zlib.error) as exc:
        raise Failed('invalid_pptx', 422) from exc
    return {'bytes': len(data), 'slides': slides}


async def still_active(pool, grant):
    who = grant.who
    if time.time() >= grant.expires:
        return False
    target = await pool._sync.support_binding(who.account_id, who.seat, grant.conversation, pool.instance_id)
    return (target is not None and target['lease_id'] == grant.lease_id
            and target['binding_id'] == who.binding_id
            and min(target['ends_at'], grant.expires) > time.time())


def allowed_path(grant, path, origin):
    conversation_path = f'backend-api/conversation/{grant.conversation}'
    return (path in (conversation_path, conversation_path + '/interpreter/download')
            or generated_files.file_resource(origin + '/' + path, origin) is not None
            or path == 'backend-api/estuary/content')


def install(app, pool, passes, forward):
    settings = pool.template
    if not (settings.managed_sessions and not settings.public_benefit and settings.control_ready
            and settings.public_origin and settings.support_download_enabled and pool._sync is not None
            and len(settings.support_download_operator_key) >= 32
            and settings.support_download_operator_key != settings.control_key):
        return
    app.state.support_download_origin = settings.public_origin
    running = asyncio.Semaphore(1)

    @app.post(VERIFY)
    async def check(request: Request):
        given = request.headers.get('x-chatshare-support-key', '').encode()
        if not hmac.compare_digest(given, settings.support_download_operator_key.encode()):
            return reply(403, error='operator_required')
        value = await bounded_json(request)
        if not target_fields(value):
            return reply(400, error='invalid_target')
        if running.locked():
            return reply(429, error='verification_busy')
        account_id, seat, conversation = value['account_id'], value['seat'], value['conversation']
        audit_id = secrets.token_hex(12)
        detail = f'{audit_id} case={value["case_id"]}'
        expires = time.time() + TTL
        if obs.CURRENT.get() is not None:
            obs.CURRENT.get().seat = seat
        opened = False
        try:
            async with running, asyncio.timeout(TTL):
                target = await pool._sync.support_binding(account_id, seat, conversation, pool.instance_id)
                if target is None or target['ends_at'] <= time.time():
                    raise Failed('ownership', 403)
                grant = Grant(seats.Pass(account_id, seat, target['binding_id']), target['lease_id'],
                              min(expires, target['ends_at']), conversation, value.get('message'), value['filename'])
                opened = True
                obs.emit('file', 'support_download.open', account_id=account_id, detail=detail)
                result = await verify(request, forward, pool, passes, grant)
                if not await still_active(pool, grant):
                    raise Failed('ownership', 403)
        except TimeoutError:
            outcome = Failed('timeout', 504)
        except RuntimeError:
            outcome = Failed('authority_unavailable', 503)
        except Failed as exc:
            outcome = exc
        else:
            obs.emit('file', 'support_download.verified', account_id=account_id, status=200, detail=detail)
            return reply(200, verified=True, audit_id=audit_id, **result)
        finally:
            if opened:
                obs.emit('file', 'support_download.close', account_id=account_id, detail=detail)
        obs.emit('file', 'support_download.failed', account_id=account_id, ok=False,
                 status=outcome.status, detail=f'{detail} {outcome.stage}')
        return reply(424, verified=False, audit_id=audit_id, stage=outcome.stage, status=outcome.status)
