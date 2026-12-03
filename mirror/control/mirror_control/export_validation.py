"""Versioned browser exports; validate scope before flattening and verify identity."""
import json
import math
import re
import subprocess
import time

SCHEMA_VERSION = 2
SESSION = '__Secure-next-auth.session-token'


class CapturedCookies(dict):
    """Validated values with absolute expiry metadata for the mirror validator."""

    def __init__(self):
        super().__init__()
        self.expires = {}


def validate_cookies(payload, now=None):
    now = time.time() if now is None else now
    if payload.get('schema_version') != SCHEMA_VERSION:
        raise RuntimeError('export schema v2 required; legacy export quarantined')
    rows = payload.get('cookies')
    if not isinstance(rows, list) or not rows:
        raise RuntimeError('cookie export missing')
    jar = CapturedCookies()
    for cookie in rows:
        if not isinstance(cookie, dict):
            raise RuntimeError('invalid cookie row')
        name, value = cookie.get('name'), cookie.get('value')
        # Google sign-in UI state is JSON, not a ChatGPT authentication cookie.
        # Omit only this known UI cookie; never loosen syntax for auth/device or
        # unknown cookies and never rewrite its value into another cookie scope.
        if name == 'g_state':
            continue
        if (not isinstance(name, str) or not re.fullmatch(r'[!#$%&\'*+.^_`|~0-9A-Za-z-]+', name)
                or not isinstance(value, str) or any(ord(c) < 33 or c in ';"\\' for c in value)):
            raise RuntimeError('invalid cookie syntax')
        if name in jar:
            raise RuntimeError('ambiguous cookie identity')
        if cookie.get('domain') not in ('chatgpt.com', '.chatgpt.com') or cookie.get('path') != '/':
            raise RuntimeError('unsupported cookie scope')
        if any(k in cookie for k in ('partitionKey', 'partitionKeyOpaque', 'partitioned', 'partition_key')):
            raise RuntimeError('partitioned cookie unsupported')
        expires = cookie.get('expires')
        if (not isinstance(expires, (int, float)) or isinstance(expires, bool)
                or not math.isfinite(expires) or (expires != -1 and expires <= now)):
            raise RuntimeError('cookie expired or expiry missing')
        jar[name] = value
        if expires != -1:
            jar.expires[name] = expires
    pieces = [n for n in jar if n.startswith(SESSION + '.')]
    if SESSION in jar and pieces:
        raise RuntimeError('mixed session cookie families')
    if pieces:
        if set(pieces) != {SESSION + '.' + str(i) for i in range(len(pieces))}:
            raise RuntimeError('incomplete session cookie family')
    if not jar.get(SESSION) and not pieces:
        raise RuntimeError('session cookie missing')
    return jar


def session_identity(jar, user_agent, proxy):
    """Read actual session through its assigned egress. Secrets only enter stdin.

    curl is already required on the worker host. No exporter-supplied URL,
    redirects, subprocess environment credentials, or raw error output is used.
    """
    def quoted(value):
        if any(ord(c) < 32 for c in value):
            raise RuntimeError('invalid verification configuration')
        return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'
    config = '\n'.join([
        'url = "https://chatgpt.com/api/auth/session"',
        'proxy = ' + quoted(proxy),
        'user-agent = ' + quoted(user_agent),
        'header = ' + quoted('Cookie: ' + '; '.join(k + '=' + v for k, v in jar.items())),
        'header = "Accept: application/json"',
    ])
    try:
        result = subprocess.run(['curl', '-q', '--config', '-', '--silent', '--fail',
            '--max-time', '30', '--max-filesize', '1048576', '--proto', '=https'],
            input=config, text=True, capture_output=True, timeout=35)
        if result.returncode:
            raise RuntimeError('upstream session verification failed')
        body = json.loads(result.stdout)
        account = body.get('account', {}).get('id')
        user = body.get('user', {}).get('id')
        if body.get('error') or not account or not user:
            raise RuntimeError('upstream session identity missing')
        return {'account_id': account, 'user_id': user}
    except (subprocess.SubprocessError, ValueError, AttributeError, OSError):
        raise RuntimeError('upstream session verification failed') from None


def verify_identity(payload, account_id, jar, user_agent, proxy):
    claimed = payload.get('upstream_identity')
    if (payload.get('account_id') != account_id or not isinstance(claimed, dict)
            or claimed.get('account_id') != account_id or not claimed.get('user_id')):
        raise RuntimeError('export identity missing or mismatched')
    actual = session_identity(jar, user_agent, proxy)
    if actual != claimed or actual['account_id'] != account_id:
        raise RuntimeError('export session belongs to a different identity')
