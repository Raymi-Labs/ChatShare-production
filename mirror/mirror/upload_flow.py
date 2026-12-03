"""Upload-only scheduling and safe diagnostics, never an authorization grant."""
import math
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit, parse_qs
from weakref import WeakKeyDictionary
from . import observability as obs

_pools = WeakKeyDictionary()
CREATE = frozenset({'backend-api/files', 'backend-api/files/upload_reservations'})


def api(path):
    return path.lstrip('/') in CREATE or path == '/backend-api/files/process_upload_stream' or bool(
        re.fullmatch(r'/backend-api/files/upload_reservations/[A-Za-z0-9_-]{1,128}/claim_and_finish', path))


def blob(url):
    p = urlsplit(url)
    return p.scheme == 'https' and p.hostname and p.hostname.endswith('.oaiusercontent.com') and p.path.startswith('/files/')


def bind(pool, gate, account):
    gate._upload_budget = _pools.setdefault(pool, {}).setdefault(account, {'until': 0})


def budget(gate):
    if not hasattr(gate, '_upload_budget'):
        gate._upload_budget = {'until': 0}
    return gate._upload_budget


class Cooling(Exception):
    def __init__(self, seconds):
        self.seconds = seconds


def check(gate):
    seconds = remaining(gate)
    if seconds:
        raise Cooling(seconds)


def remaining(gate):
    return max(0, math.ceil(budget(gate)['until'] - time.monotonic()))


def observe(gate, value):
    # Absent/invalid hints get a short local cooldown, not a guessed quota.
    try:
        delay = int(value)
    except (TypeError, ValueError):
        try:
            delay = math.ceil(parsedate_to_datetime(value).timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            delay = 30
    delay = max(1, delay)
    budget(gate)['until'] = max(budget(gate)['until'], time.monotonic() + delay)
    return remaining(gate)


def event(phase, *, ms=0, status=200, **fields):
    import json
    # Reuse the existing transport event contract on the independently released site.
    obs.emit('transport', 'transport.open_timing', status=status, ms=int(ms),
             detail=json.dumps({'route': 'upload', 'phase': phase, **fields}, separators=(',', ':')))


def expiry_seconds(url):
    try:
        value = parse_qs(urlsplit(url).query).get('se', [''])[0]
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            return None
        return int((stamp - datetime.now(timezone.utc)).total_seconds())
    except (ValueError, OverflowError):
        return None


def storage_code(headers, body):
    # Only known enum codes. Never log XML messages, signatures or headers.
    allowed = {'AuthenticationFailed', 'AuthorizationFailure', 'AuthorizationPermissionMismatch',
               'AuthorizationResourceTypeMismatch', 'AuthorizationServiceMismatch',
               'RequestBodyTooLarge', 'InvalidHeaderValue', 'InvalidQueryParameterValue',
               'ServerBusy', 'OperationTimedOut', 'BlobAlreadyExists', 'Md5Mismatch'}
    code = headers('x-ms-error-code')
    if code in allowed:
        return code
    match = re.search(rb'<Code>([A-Za-z]+)</Code>', body[:4096])
    code = match.group(1).decode('ascii') if match else ''
    return code if code in allowed else 'unclassified'
