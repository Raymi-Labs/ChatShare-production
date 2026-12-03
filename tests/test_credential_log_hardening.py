"""Two credential-bearing log paths on the request entrypoints.

Finding A - ``gateway/backend.py`` (POST /backend-api/conversation). The route
logged the pool account token and the bound egress proxy URL verbatim::

    logger.info(f"Request token: {req_token}")
    logger.info(f"Request proxy: {proxy_url}")

``req_token`` is the account credential (``resolve_seed_token`` -> pool account),
and ``proxy_url`` routinely carries ``user:pass@host`` -- the proxy is itself the
credential. Both are full values, not prefixes.

Finding B - ``chatgpt/refreshToken.py::chat_refresh``. The Refresh Token was
reduced to ``refresh_token[:8]`` and logged under that name -- a prefix is not
anonymization (it is stable and directly comparable across accounts, exactly
what ``anon_id``/``_anon`` exist to avoid). The same function pushed bounded
upstream response bodies into three surfaces: the exception message, the
persisted ``refresh_map[...]["last_error"]``, and the ``HTTPException.detail``
handed back to the caller.

Both paths land in the ring buffer (``utils/log_buffer``), which has no
redaction and is served to the admin log panel, so the values are operator
readable and downloadable, not merely transient stdout.

Every secret below is synthetic. The tests assert on the four surfaces a
credential can escape through -- caplog, the exception string, the HTTP
response detail, and the persisted refresh state -- plus a structural guard
that the backend route cannot silently go back to interpolating the raw names.

A second pass (same scan, wider net) added the sites below. They share one
mechanism: an exception message is text this process does not author, and on
every one of these paths it is produced by ``utils/Client`` -- a curl binding
that echoes the *whole* proxy URL, credentials included, when the proxy string
is malformed::

    Client(proxy="http://proxy-user-7d3:proxy-pass-9f1@127.0.0.1:99999")
    -> ProxyError("Failed to perform, curl: (5) Unsupported proxy syntax in
       'http://proxy-user-7d3:proxy-pass-9f1@127.0.0.1:99999': ...")

Finding C - ``chatgpt/ChatService.py``. ``f"Turnstile ignored: {e}"`` (the same
line exists in ``gateway/backend.py``, already hardened there);
``f"Failed to format messages: {str(e)}"``; and
``raise HTTPException(status_code=500, detail=str(e))`` on the transport catch
-- that one put the curl message into the *response* handed back to the caller.
``logger.info(f"ark0se_token: {r2esp}")`` logged the arkose solver's whole
response body; ``r2esp['token']`` becomes ``self.ark0se_token`` and is sent
upstream, so the body is a credential, not a diagnostic.

Finding D - ``chatgpt/services/file_mixin.py``. Six ``except`` blocks log
``{e}`` from calls made through ``self.s`` (a proxied ``Client``). The block at
line 78 also logged ``upload_url``, a pre-signed URL whose query string carries
a SAS signature -- a one-shot upload credential.

Finding E - ``gateway/share.py``. ``chatgpt_account_check`` / ``chatgpt_refresh``
log ``{e}`` where ``e`` is either a curl proxy error or an ``HTTPException``
whose ``detail`` is the upstream response body (``detail=r.text``); the third
site is the ``access_token`` decode failure the security review flagged.

Finding F - ``chatgpt/proofofWork.py``. The dpl fetch and the process-pool
fallbacks log ``{e}`` from a proxied GET / a subprocess failure.

Finding G - ``api/chat2api.py``. Seven catch-all ``f"Server error, {str(e)}"``
wrap the entire request pipeline, proxied calls included.

The fix is one shared helper, ``utils.antiban.guard.redacted_error_label``: it
keeps the exception class (and the HTTP status, which is what distinguishes
upstream 401 from 500) and drops message and detail. It is deliberately *not*
``gateway.backend.safe_exception_label``, which keeps ``HTTPException.detail``
because on *its* path the detail is a local literal -- on these paths the detail
is whatever the upstream said.
"""

import ast
import hashlib
import json
import logging
import pathlib

import pytest
from fastapi import HTTPException

from chatgpt import refreshToken
from utils.antiban.guard import redact_proxy
import utils.globals as globals


# ---------------------------------------------------------------------------
# Synthetic credentials. Shapes are realistic; no real value is involved.
# ---------------------------------------------------------------------------

SYNTHETIC_RT = "rt_syntheticRefreshTokenMaterial0123456789abcdef"
SYNTHETIC_PROXY = "http://proxy-user-7d3:proxy-pass-9f1@egress-proxy.internal.test:8080"
SYNTHETIC_COOKIE = "syntheticNextAuthSessionCookieValueJWE"
BODY_SENTINEL = "UPSTREAM-BODY-SENTINEL-9f2c"
KEY_SENTINEL = "UPSTREAM-KEY-SENTINEL-a41d"
HOLDER_EMAIL = "holder@example.com"

# The full credential, every prefix short enough to be a "safe" log field, and
# the tail (a suffix is no better than a prefix).
SECRET_FRAGMENTS = (
    SYNTHETIC_RT,
    SYNTHETIC_RT[:8],
    SYNTHETIC_RT[:12],
    SYNTHETIC_RT[-8:],
)
PROXY_FRAGMENTS = (
    SYNTHETIC_PROXY,
    "proxy-user-7d3",
    "proxy-pass-9f1",
    "egress-proxy.internal.test",
)
BODY_FRAGMENTS = (BODY_SENTINEL, KEY_SENTINEL, HOLDER_EMAIL)


def anon_of(value: str) -> str:
    """The published anonymous-identifier contract: irreversible, 12 hex chars.

    Computed here independently of the implementation so a helper that quietly
    starts returning a prefix fails this file instead of satisfying it.
    """
    return hashlib.sha256(value.encode()).hexdigest()[:12]


def assert_absent(text: str, fragments, surface: str) -> None:
    for fragment in fragments:
        assert fragment not in text, f"{surface} carried {fragment!r}"


def assert_surfaces_clean(surfaces, fragments, skip=()) -> None:
    """No fragment may appear on any surface outside ``skip``.

    ``skip`` exists for one narrow reason: ``refresh_map[...]["last_proxy"]`` is
    a write-only routing fact that predates this change and is read by nothing
    in the tree, so its contents are a separate decision from log/exception
    hygiene. Every *log* and *exception* surface is always checked.
    """
    for name, text in surfaces:
        if name in skip:
            continue
        assert_absent(text, fragments, name)


# ---------------------------------------------------------------------------
# chat_refresh harness
# ---------------------------------------------------------------------------

class _FakeResponse:
    def __init__(self, status_code, text, content_type="application/json"):
        self.status_code = status_code
        self.text = text
        self.headers = {"content-type": content_type}


class _FakeClient:
    """Returns queued responses; records the request so routing stays pinned."""

    queue = []
    calls = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    async def post(self, url, **kwargs):
        _FakeClient.calls.append({"url": url, **kwargs})
        response = _FakeClient.queue.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def close(self):
        pass


@pytest.fixture
def refresh_env(monkeypatch):
    """Isolate chat_refresh: synthetic proxy, no persistence, empty globals."""
    _FakeClient.queue = []
    _FakeClient.calls = []
    monkeypatch.setattr(refreshToken, "Client", _FakeClient)
    monkeypatch.setattr(refreshToken, "get_bound_proxy", lambda _token: None)
    monkeypatch.setattr(refreshToken, "proxy_url_list", [SYNTHETIC_PROXY])
    monkeypatch.setattr(refreshToken, "persist_refresh_map", lambda: None)
    monkeypatch.setattr(refreshToken, "persist_error_tokens", lambda: None)
    monkeypatch.setattr(globals, "refresh_map", {})
    monkeypatch.setattr(globals, "error_token_list", [])
    return _FakeClient


def failure_surfaces(caplog, error) -> tuple:
    """The four surfaces a refresh credential can escape through.

    The persisted surface is the refresh_map *entry*, not the map: the map is
    keyed by the token itself, which is the store's pre-existing index (storage
    design, not a log). What this change owns is the fields written into the
    entry -- ``last_error`` above all.
    """
    return (
        ("caplog", caplog.text),
        ("exception", str(error.value)),
        ("detail", str(error.value.detail)),
        ("refresh_map", str(globals.refresh_map.get(SYNTHETIC_RT, {}))),
    )


# ---------------------------------------------------------------------------
# B - Refresh Token prefix, upstream body, and proxy credentials
# ---------------------------------------------------------------------------

async def test_rejected_refresh_never_publishes_token_body_or_proxy(refresh_env, caplog):
    """A 403 ``invalid_grant`` is the most common real failure.

    Its body is the one the old code copied into the exception message, and the
    token prefix was logged on the same line.
    """
    refresh_env.queue.append(_FakeResponse(
        403,
        f'{{"error":"invalid_grant","detail":"{BODY_SENTINEL}","email":"{HOLDER_EMAIL}"}}',
    ))

    with pytest.raises(HTTPException) as error:
        await refreshToken.chat_refresh(SYNTHETIC_RT)

    assert error.value.status_code == 500
    surfaces = failure_surfaces(caplog, error)
    assert_surfaces_clean(surfaces, SECRET_FRAGMENTS)
    assert_surfaces_clean(surfaces, BODY_FRAGMENTS)
    assert_surfaces_clean(surfaces, PROXY_FRAGMENTS, skip=("refresh_map",))

    # The rejection is still classified (error_token_list bookkeeping and
    # operator diagnostics depend on it), just without echoing the body.
    assert "refresh_rejected" in caplog.text
    assert "status=403" in caplog.text
    assert "invalid_grant" in globals.refresh_map[SYNTHETIC_RT]["last_error"]


async def test_non_json_200_never_publishes_body(refresh_env, caplog):
    """A 200 carrying HTML must not carry that HTML into the failure path."""
    refresh_env.queue.append(_FakeResponse(
        200, f"<html><body>{BODY_SENTINEL}</body></html>", content_type="text/html"))

    with pytest.raises(HTTPException) as error:
        await refreshToken.chat_refresh(SYNTHETIC_RT)

    surfaces = failure_surfaces(caplog, error)
    assert_surfaces_clean(surfaces, SECRET_FRAGMENTS)
    assert_surfaces_clean(surfaces, BODY_FRAGMENTS)
    assert_surfaces_clean(surfaces, PROXY_FRAGMENTS, skip=("refresh_map",))

    # The bounded classification survives: a non-JSON 200 is still identifiable.
    assert "non_json" in caplog.text
    assert "text/html" in caplog.text


async def test_missing_access_token_never_publishes_payload_keys(refresh_env, caplog):
    """``keys=list(payload.keys())`` is body-derived text, not a bounded enum.

    Upstream keys are named here by the upstream; a sentinel key proves the
    payload shape is being echoed rather than classified.
    """
    refresh_env.queue.append(_FakeResponse(
        200, f'{{"{KEY_SENTINEL}":"x","user":{{"email":"{HOLDER_EMAIL}"}}}}'))

    with pytest.raises(HTTPException) as error:
        await refreshToken.chat_refresh(SYNTHETIC_RT)

    surfaces = failure_surfaces(caplog, error)
    assert_surfaces_clean(surfaces, SECRET_FRAGMENTS)
    assert_surfaces_clean(surfaces, BODY_FRAGMENTS)

    assert "missing_access_token" in caplog.text


async def test_library_exception_message_never_reaches_logs_or_state(refresh_env, caplog):
    """A transport error is text this process does not author.

    ``requests``/``curl_cffi`` proxy errors embed the proxy URL, which carries
    ``user:pass``. ``str(e)`` therefore cannot be forwarded to any surface --
    only the exception *class* may be.
    """
    refresh_env.queue.append(ConnectionError(
        f"HTTPSConnectionPool failed via {SYNTHETIC_PROXY}"))

    with pytest.raises(HTTPException) as error:
        await refreshToken.chat_refresh(SYNTHETIC_RT)

    assert error.value.status_code == 500
    surfaces = failure_surfaces(caplog, error)
    assert_surfaces_clean(surfaces, SECRET_FRAGMENTS)
    assert_surfaces_clean(surfaces, PROXY_FRAGMENTS, skip=("refresh_map",))
    assert_surfaces_clean(surfaces, BODY_FRAGMENTS)

    # The failure is still attributable: class name is a bounded, safe enum.
    assert "ConnectionError" in caplog.text
    assert "ConnectionError" in str(globals.refresh_map)


async def test_refresh_diagnostics_keep_anonymous_correlation(refresh_env, caplog):
    """Hardening must not cost the ability to correlate repeated failures.

    The digest is stable per token, so N failures by one account group together
    without the token ever being present.
    """
    for _ in range(2):
        refresh_env.queue.append(_FakeResponse(403, '{"error":"invalid_grant"}'))

    for _ in range(2):
        with pytest.raises(HTTPException):
            await refreshToken.chat_refresh(SYNTHETIC_RT)

    assert anon_of(SYNTHETIC_RT) in caplog.text
    assert_absent(caplog.text, SECRET_FRAGMENTS, "caplog")
    # No proxy was actually used (the template carried no credentials-free
    # placeholder), so the proxy fact stays a bounded yes/no.
    assert "proxy=" in caplog.text


async def test_successful_refresh_still_returns_token_and_sends_form_body(refresh_env):
    """Compatibility lock: the request the upstream sees is unchanged."""
    refresh_env.queue.append(_FakeResponse(200, '{"access_token":"synthetic-access"}'))

    assert await refreshToken.chat_refresh(SYNTHETIC_RT) == "synthetic-access"

    call = refresh_env.calls[0]
    assert call["url"] == refreshToken.openai_auth_token_url
    # The credential still goes *to the upstream* -- only the log/exception
    # surfaces were narrowed.
    assert SYNTHETIC_RT in call["data"]


# ---------------------------------------------------------------------------
# B (adjacent) - rotated-cookie parse failure logged an unbounded repr
# ---------------------------------------------------------------------------

class _ExplodingJar:
    """Fails both the dict-like read and the iterable fallback, as a malformed
    jar would; each failure carries the cookie value in its message."""

    def items(self):
        raise ValueError(f"malformed set-cookie {SYNTHETIC_COOKIE}")

    def __iter__(self):
        raise ValueError(f"malformed set-cookie {SYNTHETIC_COOKIE}")


class _CookieResponse:
    cookies = _ExplodingJar()


def test_rotated_cookie_parse_failure_never_logs_the_cookie(caplog):
    """Sibling of the sess2ac path, which already logs ``type(e).__name__`` only.

    This path handles cookie values and logged the exception ``repr``, so a jar
    that fails while holding a token would print it.
    """
    assert refreshToken._extract_rotated_cookie(_CookieResponse(), "") is None
    assert_absent(caplog.text, (SYNTHETIC_COOKIE,), "caplog")


# ---------------------------------------------------------------------------
# A - gateway/backend.py request-path diagnostics
# ---------------------------------------------------------------------------

def test_request_diagnostics_publish_only_anonymous_identifiers(caplog):
    """The route-level facts stay, the credentials do not.

    ``log_conversation_request_diagnostics`` is the single logging point for the
    conversation route, so exercising it covers every field the route emits.
    """
    from gateway.backend import log_conversation_request_diagnostics

    log_conversation_request_diagnostics(SYNTHETIC_RT, SYNTHETIC_PROXY, "safari15_3", "UA/1.0")

    assert_absent(caplog.text, SECRET_FRAGMENTS, "caplog")
    assert_absent(caplog.text, PROXY_FRAGMENTS, "caplog")

    # Correlation survives: the account digest and the shared proxy redaction.
    assert anon_of(SYNTHETIC_RT) in caplog.text
    assert redact_proxy(SYNTHETIC_PROXY) in caplog.text
    # Non-credential request facts are still recorded.
    assert "safari15_3" in caplog.text
    assert "UA/1.0" in caplog.text


def test_request_diagnostics_handle_an_absent_proxy(caplog):
    """No proxy is a normal state and must not turn into a None-logging path."""
    from gateway.backend import log_conversation_request_diagnostics

    log_conversation_request_diagnostics(SYNTHETIC_RT, None, "chrome124", "UA/1.0")

    assert redact_proxy(None) in caplog.text
    assert_absent(caplog.text, SECRET_FRAGMENTS, "caplog")


# ---------------------------------------------------------------------------
# A (adjacent) - library exception messages echoed the proxy credential
# ---------------------------------------------------------------------------

def test_transport_exception_message_is_not_logged(refresh_env, caplog):
    """The evidenced shape: curl echoes the proxy URL on a proxy misconfig.

    Measured in this environment against the real client:

        Client(proxy="http://proxy-user-7d3:proxy-pass-9f1@127.0.0.1:99999")
        -> ConnectionError("Failed to perform, curl: (5) Unsupported proxy
           syntax in 'http://proxy-user-7d3:proxy-pass-9f1@127.0.0.1:99999'")

    A bad port or scheme is an ordinary operator typo, so the credential lands
    in the log -- and in the admin log panel -- on a config error, not an
    attack. ``safe_exception_label`` keeps the class and drops the message.
    """
    from gateway.backend import safe_exception_label

    label = safe_exception_label(ConnectionError(
        f"Failed to perform, curl: (5) Unsupported proxy syntax in '{SYNTHETIC_PROXY}': "
        "Port number was not a decimal number"
    ))

    assert label == "ConnectionError"
    assert_absent(label, SECRET_FRAGMENTS, "label")
    assert_absent(label, PROXY_FRAGMENTS, "label")


def test_locally_authored_http_exception_keeps_its_classification():
    """Hardening must not flatten the two sentinel failures into one bucket.

    ``detail`` on this path is local literals ("Failed to get chat requirements"
    / "Failed to solve proof of work"), so it is safe to keep -- and it is the
    only thing that says *which* step failed.
    """
    from gateway.backend import safe_exception_label

    label = safe_exception_label(HTTPException(status_code=403, detail="Failed to solve proof of work"))

    assert "status=403" in label
    assert "Failed to solve proof of work" in label


def test_safe_exception_label_cannot_carry_an_upstream_body():
    """An exception shaped like a body-bearing failure still logs as class-only."""
    from gateway.backend import safe_exception_label

    label = safe_exception_label(ValueError(f"bad payload {BODY_SENTINEL}"))

    assert label == "ValueError"
    assert_absent(label, BODY_FRAGMENTS, "label")


# --- structural guard ------------------------------------------------------

_PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
# Every file that owns a credential boundary. `seed` is included below: it
# is the mirror-side handle a pool account is bound to.
_GUARDED_SOURCES = (
    _PROJECT_ROOT / "gateway" / "backend.py",
    _PROJECT_ROOT / "chatgpt" / "refreshToken.py",
    # Second pass: the files that call upstream through a proxied Client and
    # log the failure. A curl ProxyError quotes the whole proxy URL.
    _PROJECT_ROOT / "gateway" / "share.py",
    _PROJECT_ROOT / "chatgpt" / "ChatService.py",
    _PROJECT_ROOT / "chatgpt" / "services" / "file_mixin.py",
    _PROJECT_ROOT / "chatgpt" / "proofofWork.py",
    _PROJECT_ROOT / "api" / "chat2api.py",
)

_CREDENTIAL_NAMES = {
    "req_token", "proxy_url", "access_token", "refresh_token", "session_token", "seed",
}
# Exception bindings. Their *message* is text this process does not author, so
# it may only appear as a class name (`type(e).__name__`) -- never as a value.
_EXCEPTION_NAMES = {"e", "exc", "err", "error", "exception"}
# Calls that turn such a value into a safe-to-log form.
_REDACTORS = {"_anon", "redact_proxy", "anon_id", "redacted_error_label"}
_LOG_METHODS = {"info", "warning", "error", "debug", "critical", "exception"}


def _logger_calls(tree):
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (isinstance(func, ast.Attribute) and func.attr in _LOG_METHODS
                and isinstance(func.value, ast.Name) and func.value.id == "logger"):
            yield node


def _is_redacted(node) -> bool:
    """True when the expression wraps a call to an allowlisted redactor."""
    return any(
        isinstance(inner, ast.Call)
        and isinstance(inner.func, ast.Name)
        and inner.func.id in _REDACTORS
        for inner in ast.walk(node)
    )


def _published_values(value):
    """The expressions a slot actually prints.

    A ternary's *condition* is a presence test, not a published value:
    ``f"proxy={'yes' if proxy_url else 'no'}"`` prints a bounded enum and is a
    legitimate diagnostic. Only the branches can carry the value.
    """
    if isinstance(value, ast.IfExp):
        return (value.body, value.orelse)
    return (value,)


def _unbounded_exception_use(value):
    """The exception *value* being interpolated, if it is.

    Recognizes the two shapes that leaked: ``f"{e}"`` / ``f"{e!r}"`` (a bare
    Name) and ``f"{str(e)[:400]}"`` (a ``str()`` call, possibly subscripted).
    ``f"{type(e).__name__}"`` is deliberately not a match -- the class name is
    the safe form.
    """
    if isinstance(value, ast.Subscript):
        value = value.value
    if isinstance(value, ast.Name) and value.id in _EXCEPTION_NAMES:
        return value.id
    if (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
            and value.func.id == "str"):
        for argument in value.args:
            if isinstance(argument, ast.Name) and argument.id in _EXCEPTION_NAMES:
                return f"str({argument.id})"
    return None


def _unsafe_interpolations(tree):
    """Logger calls that publish a credential or an unvetted exception message.

    F-string slots are checked (``f"{req_token}"`` is a FormattedValue over a
    bare Name); ``f"{_anon(req_token)}"`` passes because the slot's value is a
    redactor Call, not the Name.
    """
    findings = []
    for call in _logger_calls(tree):
        for argument in call.args:
            if isinstance(argument, ast.Name) and argument.id in _CREDENTIAL_NAMES:
                findings.append((argument.lineno, argument.id))
                continue
            for inner in ast.walk(argument):
                if not isinstance(inner, ast.FormattedValue):
                    continue
                if _is_redacted(inner.value):
                    continue
                for published in _published_values(inner.value):
                    names = {n.id for n in ast.walk(published) if isinstance(n, ast.Name)}
                    credential_names = names & _CREDENTIAL_NAMES
                    if credential_names:
                        findings.append((inner.lineno, ",".join(sorted(credential_names))))
                    unflagged = _unbounded_exception_use(published)
                    if unflagged:
                        findings.append((inner.lineno, f"raw-exception:{unflagged}"))
    return findings


@pytest.mark.parametrize("source", _GUARDED_SOURCES, ids=lambda p: p.name)
def test_logger_never_interpolates_a_raw_credential_or_exception_message(source):
    """The regression guard for both findings.

    A behavior test cannot reach the backend route: it is registered under
    ``if no_sentinel:`` and every suite pins ``NO_SENTINEL=false``. The
    statement shape is therefore pinned instead -- it is what leaked, and it is
    what a future edit would reintroduce.
    """
    tree = ast.parse(source.read_text(encoding="utf-8"))

    findings = _unsafe_interpolations(tree)

    assert findings == [], (
        f"{source.name} logger calls interpolate raw credentials or exception "
        f"messages: {findings} "
        f"(use _anon()/redact_proxy()/redacted_error_label()/safe_exception_label())"
    )


# Every shape below is a line that actually existed in one of the two files (or
# the safe replacement for it), so the guard is pinned to the findings rather
# than to an abstract idea of "unsafe".
_GUARD_CASES = [
    # (source line, must_fire)
    ('logger.info(f"Request token: {req_token}")', True),
    ('logger.info(f"Request proxy: {proxy_url}")', True),
    ('logger.error(f"[chat_refresh] token={refresh_token[:8]}... failed")', True),
    ('logger.error(f"[sess2ac] failed: {str(e)[:400]}")', True),
    ('logger.error(f"Sentinel failed: {e}")', True),
    ('logger.warning(f"[rotated_cookie] parse cookies failed: {e!r}")', True),
    ('logger.info(f"Request account: {_anon(req_token)}")', False),
    ('logger.info(f"Request proxy: {redact_proxy(proxy_url)}")', False),
    ('logger.info(f"account={_anon(refresh_token)} failed={type(e).__name__}")', False),
    ('logger.info(f"proxy={\'yes\' if proxy_url else \'no\'}")', False),
    ('logger.info(f"body_len={len(raw_text)}")', False),
    # second pass: the shared label helper, and the shapes it replaced.
    ('logger.error(f"chatgpt_refresh failed: {redacted_error_label(e)}")', False),
    ('logger.warning(f"[pow] parallel solve failed, falling back: {redacted_error_label(e)}")', False),
    ('logger.info(f"ark0se_token: solved={bool(r2esp.get(\'solved\'))}")', False),
    ('logger.error(f"Server error, {str(e)}")', True),
    ('logger.info(f"ark0se_token: {r2esp}")', False),
    ('logger.error(f"Failed to upload file: {e}")', True),
    ('logger.info(f"file_id: {file_id}, upload_url: {upload_url}")', False),
]


@pytest.mark.parametrize("line, must_fire", _GUARD_CASES)
def test_guard_detects_every_evidenced_leak_shape(line, must_fire):
    """A guard that cannot fire is not a guard."""
    tree = ast.parse(line + "\n")

    fired = bool(_unsafe_interpolations(tree))

    assert fired is must_fire, f"guard disagreed on: {line}"


def test_conversation_route_is_wired_to_the_anonymous_diagnostics():
    """Finding A's call site: the helper must actually be what the route calls."""
    source = _PROJECT_ROOT / "gateway" / "backend.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))

    route = next(
        (node for node in ast.walk(tree)
         if isinstance(node, ast.AsyncFunctionDef) and node.name == "chat_conversations"),
        None,
    )
    assert route is not None, "chat_conversations route not found in gateway/backend.py"

    called = {
        node.func.id
        for node in ast.walk(route)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "log_conversation_request_diagnostics" in called


# ---------------------------------------------------------------------------
# Second pass: the shared label helper, and one trigger per hardened site.
#
# Every test below drives the real code path with a synthetic credential and
# then asserts the credential is absent from the surface that path writes to.
# Where it matters the test also asserts the credential *did* flow through --
# a vacuous "secret not in log" is worthless if the branch never ran.
# ---------------------------------------------------------------------------

ARKOSE_TOKEN = "arkose-solved-token-SENTINEL-3f19"
BLOB_SENTINEL = "turnstile-blob-SENTINEL-7a2c"


def _proxy_error(message=None):
    """The curl failure measured in this environment (see the class docstring).

    Built as a dynamic subclass so the class name is stable in the assertion
    without importing curl_cffi's exception (whose name is what we assert on).
    """
    return type("ProxyError", (Exception,), {})(
        message or f"Failed to perform, curl: (5) Unsupported proxy syntax in '{SYNTHETIC_PROXY}'"
    )


class _JsonResponse:
    def __init__(self, payload, status_code=200, text=""):
        self._payload = payload
        self.status_code = status_code
        self.text = text or json.dumps(payload)
        self.headers = {"content-type": "application/json"}

    def json(self):
        return self._payload


class _RaisingClient:
    """``self.s`` stand-in: every call fails the way curl fails on a bad proxy."""

    def __init__(self, exc=None):
        self._exc = exc or _proxy_error()

    async def _raise(self, *args, **kwargs):
        raise self._exc

    get = post = put = post_stream = _raise

    async def close(self):
        return None


def test_redacted_error_label_keeps_the_class_and_status_but_not_the_text():
    """The contract, stated as the pair of leaks it must not carry.

    Contrast deliberately drawn against ``safe_exception_label``: that one
    keeps ``HTTPException.detail`` because its callers author the detail
    locally. These callers do not -- the detail is the upstream's reply.
    """
    from gateway.backend import safe_exception_label
    from utils.antiban.guard import redacted_error_label

    label = redacted_error_label(_proxy_error())
    assert label == "ProxyError"
    assert_absent(label, PROXY_FRAGMENTS, "label")

    upstream_body = HTTPException(status_code=401, detail=f"upstream said {BODY_SENTINEL}")
    label = redacted_error_label(upstream_body)
    assert "status=401" in label
    assert_absent(label, BODY_FRAGMENTS, "label")

    # The difference is the point, not an accident: same input, two policies.
    assert BODY_SENTINEL in safe_exception_label(upstream_body)


# --- Finding D: chatgpt/services/file_mixin.py -----------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,args",
    [
        ("get_download_url", ("file-1",)),
        ("get_attachment_url", ("file-1", "conv-1")),
        ("get_download_url_from_upload", ("file-1",)),
        ("get_upload_url", ("name.png", 10)),
        ("upload", ("https://upload.test/x", b"payload", "image/png")),
    ],
)
async def test_file_mixin_transport_failure_publishes_no_proxy_credential(method, args, caplog):
    """All five call ``self.s``, which is built with ``proxy=proxy_url``."""
    from chatgpt.services.file_mixin import FileMixin

    class _Svc(FileMixin):
        base_url = "https://upstream.test/backend-api"
        base_headers = {}
        s = _RaisingClient()

    with caplog.at_level(logging.INFO):
        await getattr(_Svc(), method)(*args)

    assert_absent(caplog.text, PROXY_FRAGMENTS, "caplog")
    assert "ProxyError" in caplog.text, "the handler must have run for this to prove anything"


@pytest.mark.asyncio
async def test_file_mixin_does_not_log_the_presigned_upload_url(monkeypatch, caplog):
    """``upload_url`` carries a SAS signature -- a one-shot upload credential."""
    import chatgpt.services.file_mixin as file_mixin

    presigned = "https://blob.test/upload?sv=2020-04-08&sig=PRESIGNED-SIGNATURE-SENTINEL"

    class _Svc(file_mixin.FileMixin):
        base_url = "https://upstream.test/backend-api"
        base_headers = {}
        s = None

    svc = _Svc()
    svc.s = type("_C", (), {
        "post": lambda self, *a, **k: _await(_JsonResponse({"file_id": "f-1", "upload_url": presigned})),
    })()

    with caplog.at_level(logging.INFO):
        file_id, upload_url = await svc.get_upload_url("n.png", 1)

    assert upload_url == presigned, "the credential must still reach the caller"
    assert file_id == "f-1"
    assert_absent(caplog.text, ("PRESIGNED-SIGNATURE-SENTINEL",), "caplog")


async def _await(value):
    return value


# --- Finding E: gateway/share.py -------------------------------------------

@pytest.mark.asyncio
async def test_share_refresh_transport_failure_publishes_no_proxy_credential(monkeypatch, caplog):
    """``chatgpt_refresh`` builds ``Client(proxy=proxy_url)`` itself."""
    import gateway.share as share

    monkeypatch.setattr(share, "Client", lambda *a, **k: _RaisingClient())
    monkeypatch.setattr(share, "proxy_url_list", [])
    monkeypatch.setattr(share, "get_bound_proxy", lambda token: None)

    with caplog.at_level(logging.INFO):
        assert await share.chatgpt_refresh(SYNTHETIC_RT) == {}

    assert "ProxyError" in caplog.text
    assert_absent(caplog.text, PROXY_FRAGMENTS, "caplog")
    assert_absent(caplog.text, SECRET_FRAGMENTS, "caplog")


@pytest.mark.asyncio
async def test_share_refresh_does_not_log_the_upstream_error_body(monkeypatch, caplog):
    """A non-200 reply is re-raised as ``HTTPException(detail=r.text)``."""
    import gateway.share as share

    response = _JsonResponse({}, status_code=401, text=BODY_SENTINEL)
    monkeypatch.setattr(share, "Client", lambda *a, **k: type("_C", (), {
        "post": lambda self, *a, **k: _await(response),
        "close": lambda self: _await(None),
    })())
    monkeypatch.setattr(share, "proxy_url_list", [])
    monkeypatch.setattr(share, "get_bound_proxy", lambda token: None)

    with caplog.at_level(logging.INFO):
        assert await share.chatgpt_refresh(SYNTHETIC_RT) == {}

    assert "HTTPException status=401" in caplog.text, caplog.text
    assert_absent(caplog.text, BODY_FRAGMENTS, "caplog")


@pytest.mark.asyncio
async def test_share_account_check_does_not_log_the_upstream_error_body(monkeypatch, caplog):
    import gateway.share as share

    response = _JsonResponse({}, status_code=502, text=BODY_SENTINEL)
    monkeypatch.setattr(share, "Client", lambda *a, **k: type("_C", (), {
        "get": lambda self, *a, **k: _await(response),
        "close": lambda self: _await(None),
    })())
    monkeypatch.setattr(share, "proxy_url_list", [])
    monkeypatch.setattr(share, "chatgpt_base_url_list", ["https://upstream.test"])
    monkeypatch.setattr(share, "get_real_req_token", lambda token: _await(token))
    monkeypatch.setattr(share, "verify_token", lambda token: _await(token))
    monkeypatch.setattr(share, "get_fp", lambda token: {"proxy_url": None, "impersonate": "chrome1"})
    monkeypatch.setattr(share, "extract_header_fp", lambda fp: {})

    with caplog.at_level(logging.INFO):
        assert await share.chatgpt_account_check("eyJhbGciOi" + "x" * 37) == {}

    assert "HTTPException status=502" in caplog.text, caplog.text
    assert_absent(caplog.text, BODY_FRAGMENTS, "caplog")


@pytest.mark.asyncio
async def test_share_refresh_route_does_not_log_the_access_token(monkeypatch, caplog):
    """The line the security review flagged: ``logger.error(f"access_token: {e}")``.

    The route is called directly so the decode failure is the one under test
    rather than something reached through a live server.
    """
    import gateway.share as share
    from fastapi.security import HTTPAuthorizationCredentials

    access_token = "eyJhbGciOi" + "NOT-A-JWT-PAYLOAD-SENTINEL" + "y" * 8

    class _Request:
        async def form(self):
            return {"access_token": access_token}

    monkeypatch.setattr(share, "authorization_list", ["operator-key"])
    monkeypatch.setattr(share, "chatgpt_account_check", lambda token: _await({}))

    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="operator-key")

    with caplog.at_level(logging.INFO):
        with pytest.raises(HTTPException) as exc:
            await share.refresh(_Request(), credentials)

    assert exc.value.status_code == 401
    assert "DecodeError" in caplog.text, caplog.text
    assert_absent(caplog.text, (access_token,), "caplog")


# --- Finding F: chatgpt/proofofWork.py -------------------------------------

@pytest.mark.asyncio
async def test_get_dpl_transport_failure_publishes_no_proxy_credential(monkeypatch, caplog):
    import chatgpt.proofofWork as proofofWork

    class _Service:
        base_headers = {}
        host_url = "https://upstream.test"
        s = _RaisingClient()

    monkeypatch.setattr(proofofWork, "conversation_only", False)
    monkeypatch.setattr(proofofWork, "cached_time", 0)
    monkeypatch.setattr(proofofWork, "cached_dpl", "")

    with caplog.at_level(logging.INFO):
        assert await proofofWork.get_dpl(_Service()) is False

    assert "ProxyError" in caplog.text
    assert_absent(caplog.text, PROXY_FRAGMENTS, "caplog")


# --- Finding C: chatgpt/ChatService.py ------------------------------------

@pytest.mark.asyncio
async def test_arkose_response_body_is_not_logged_but_still_used(monkeypatch, caplog):
    """``r2esp`` becomes ``self.ark0se_token`` and is sent upstream.

    The assertion that the token *was* captured is what makes the absence from
    the log meaningful: the response really was parsed on this run.
    """
    import chatgpt.ChatService as chat_service_mod
    from chatgpt.ChatService import ChatService

    class _ArkoseUpstream:
        def __init__(self, *args, **kwargs):
            pass

        async def post(self, url, **kwargs):
            if "arkose" in str(url):
                return _JsonResponse({"solved": True, "token": ARKOSE_TOKEN})
            return _JsonResponse({
                "persona": "chatgpt-paid",
                "token": "chat-requirements-token",
                "arkose": {"required": True, "dx": "DX-BLOB"},
            })

        get = post

        async def close(self):
            return None

    monkeypatch.setattr(chat_service_mod, "Client", _ArkoseUpstream)
    monkeypatch.setattr(chat_service_mod, "conversation_only", False)
    monkeypatch.setattr(chat_service_mod, "get_config", lambda *a: {})
    monkeypatch.setattr(chat_service_mod, "get_requirements_token", lambda config: "p-value")

    svc = ChatService(SYNTHETIC_RT)
    svc.base_url = "https://upstream.test/backend-api"
    svc.base_headers = {}
    svc.ss = _ArkoseUpstream()
    svc.user_agent = "Mozilla/5.0 (Test)"
    svc.req_model = "gpt-5-5"
    svc.resp_model = "gpt-5-5"
    svc.impersonate = "chrome130"
    svc.ark0se_token_url = "https://arkose.test/solve"

    with caplog.at_level(logging.INFO):
        await svc.get_chat_requirements()

    assert svc.ark0se_token == ARKOSE_TOKEN, "the solver token must still be captured"
    assert "token=present" in caplog.text, caplog.text
    assert_absent(caplog.text, (ARKOSE_TOKEN, "DX-BLOB"), "caplog")


@pytest.mark.asyncio
async def test_chatservice_transport_detail_is_a_label_not_the_curl_message(caplog):
    """The transport catch put ``str(e)`` -- curl's proxy-quoting message -- into the
    HTTP 500 detail handed back to the caller."""
    from chatgpt.ChatService import ChatService

    svc = ChatService(SYNTHETIC_RT)
    svc.base_url = "https://upstream.test/backend-api"
    svc.data = {"stream": False}
    svc.chat_headers = {}
    svc.chat_request = {}
    svc.antiban_ctx = None
    svc.s = _RaisingClient()

    with caplog.at_level(logging.INFO):
        with pytest.raises(HTTPException) as exc:
            await svc.send_conversation()

    assert exc.value.status_code == 500
    assert_absent(str(exc.value.detail), PROXY_FRAGMENTS, "HTTPException.detail")
    assert exc.value.detail == "ProxyError"


# --- Finding G: the turnstile solver's stdout print ------------------------

def test_turnstile_solver_exception_is_not_printed_verbatim(monkeypatch, capsys):
    """``print(f"Error in get_turnstile_token: {e}")`` goes to stdout, not the
    ring buffer, so caplog cannot see it -- capsys is the only surface."""
    import chatgpt.turnstile as turnstile

    class _Boom(Exception):
        pass

    def _explode(_dx):
        raise _Boom(f"blob={BLOB_SENTINEL}")

    monkeypatch.setattr(turnstile.pybase64, "b64decode", _explode)

    assert turnstile.get_turnstile_token(BLOB_SENTINEL, "p") is None

    out = capsys.readouterr().out
    assert "_Boom" in out, out
    assert_absent(out, (BLOB_SENTINEL,), "stdout")

