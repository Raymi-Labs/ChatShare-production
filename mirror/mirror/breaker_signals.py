"""Report strong per-account failure signals to the public site (T1).

Two signals, both observed on already-authorized seat traffic, never probed:

* the upstream *document* for a seat is the signed-out shell: it carries the
  shell's own ``"anonymous":true`` marker and no signed-in state (see
  ``anonymous_document`` for the measured samples). The upstream frontend then
  shows its own login dialog over the chat.
* a *core* API answered 401 for a seat.

Signals go through the durable ledger outbox, so a site restart loses none and
the request path never waits on the site. Per account and kind at most one
signal is queued per ``MIN_GAP`` seconds to keep the outbox small.

Replacing an anonymous document with a local page is a separate, opt-in switch
(``MIRROR_ANON_DOCUMENT_FALLBACK=1``): a wrong "anonymous" verdict would block
every seat on a healthy account, so it stays off until shadow data is reviewed.
"""
from __future__ import annotations

import os
import re
import time

CORE_401 = re.compile(r'^backend-api/(me|settings/user|conversation/[A-Za-z0-9_-]{1,128}|conversations)$')
MIN_GAP = 10.0
_last: dict[tuple[str, str], float] = {}


def fallback_enabled() -> bool:
    return os.environ.get('MIRROR_ANON_DOCUMENT_FALLBACK', '') == '1'


def report(sync, account_id, kind, seat) -> bool:
    if sync is None or not account_id:
        return False
    key = (account_id, kind)
    now = time.monotonic()
    if now - _last.get(key, -MIN_GAP) < MIN_GAP:
        return False
    _last[key] = now
    sync._put('breaker/signal', {'account_id': account_id, 'kind': kind, 'seat': seat or ''})
    return True


def anonymous_document(status, raw: bytes) -> bool:
    """A 200 chat document that is the upstream signed-out shell.

    Decided from real documents, structure only (acceptance, 2026-11-03):

    ==================  ==========  ========  ===============  ===========  =========
    sample              authStatus  planType  "anonymous":true  unauth-mweb  bytes
    ==================  ==========  ========  ===============  ===========  =========
    healthy Plus (x2)   logged_in   plus      0                0            ~716 KB
    healthy Pro         logged_in   pro       0                0            717 KB
    no cookies          -           -         1                149          454 KB
    dead Plus ..e4b568  -           -         1                149          467 KB
    ==================  ==========  ========  ===============  ===========  =========

    The account fields of a signed-in page sit at 681-714 KB, past the 400 KB
    the first version scanned, so every healthy page read as anonymous. The
    whole body is scanned now, and a page is anonymous only when it carries
    the shell's own marker (``"anonymous":true``) *and* no signed-in state
    (``authStatus`` logged_in, or the account fields). A document with neither
    (truncated, an error page, a new upstream build) is not a signal: a wrong
    "anonymous" verdict takes a healthy account out of the pool.
    """
    if status != 200 or not raw:
        return False
    text = raw.decode('utf-8', 'replace')
    from .upstream import _signed_in
    if _signed_in(text) or SIGNED_IN.search(text):
        return False
    return bool(ANONYMOUS.search(text))


ANONYMOUS = re.compile(r'\\?"anonymous\\?":\s*true')
SIGNED_IN = re.compile(r'\\?"authStatus\\?":\s*\\?"logged_in')


def observe_status(sync, account_id, seat, rest, status) -> bool:
    if status != 401 or not CORE_401.fullmatch(rest.split('?', 1)[0]):
        return False
    return report(sync, account_id, 'core_401', seat)


def reset() -> None:
    _last.clear()
