"""Obtain a real seat pass over plain HTTP, then talk to the mirror.

The pass is the product's own authorization artifact: the site issues a
one-time entry ticket, the mirror redeems it server-to-server, and the browser
is left holding only a signed cookie.  Doing this over HTTP rather than in a
browser is what lets L1 run in seconds and keeps it independent of the SPA.

Environment (no secret is ever written to disk or printed):

    MIRROR_E2E_EMAIL       site login
    MIRROR_E2E_PASSWORD    site login
    MIRROR_E2E_BASE        site origin, e.g. https://chatshare.tv
    MIRROR_E2E_MIRROR      chat origin, e.g. https://chat.chatshare.tv

Optional:

    MIRROR_E2E_HOST        Host header for mirror requests (default: the
                           netloc of MIRROR_E2E_MIRROR).  This exists because
                           one real outage was an nginx vhost answering with
                           the wrong Host, and a URL that resolves is not the
                           same fact as a Host the mirror expects.
    MIRROR_E2E_SITE_HOST   Host header for site requests (default: netloc).
    MIRROR_E2E_INSECURE=1  do not verify TLS (staging only).
    MIRROR_E2E_TIMEOUT     per-request timeout in seconds (default 30).

The pass value and the site session cookie are credentials.  `SeatSession`
keeps them out of `repr`, and every error path runs through `redact`.
"""
from __future__ import annotations

import json
import os
import re
import ssl
import time
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from urllib.parse import urlsplit

from mirror import seats


class SessionError(RuntimeError):
    """A precondition was present but the real handshake failed."""


class SkipSession(RuntimeError):
    """Credentials or a documented prerequisite are absent."""


REQUIRED_ENV = ("MIRROR_E2E_EMAIL", "MIRROR_E2E_PASSWORD",
                "MIRROR_E2E_BASE", "MIRROR_E2E_MIRROR")

_BINDING = re.compile(r'data-binding="([A-Za-z0-9_-]{8,128})"')
_PASS_IN_TEXT = re.compile(r"__chatshare_seat=[^;\s\"']+")


def credentials_present() -> bool:
    return all(os.environ.get(name) for name in REQUIRED_ENV)


def missing_env() -> list[str]:
    return [name for name in REQUIRED_ENV if not os.environ.get(name)]


def redact(text: object, *secrets: str) -> str:
    """Remove credentials from anything that is about to be printed."""
    value = str(text)
    for secret in secrets:
        if secret:
            value = value.replace(secret, "<redacted>")
    return _PASS_IN_TEXT.sub("__chatshare_seat=<redacted>", value)


def mask_email(address: str) -> str:
    """Enough to identify which account was used, never the full address."""
    local, _, domain = address.partition("@")
    if not domain:
        return "<invalid-email>"
    return f"{local[:1]}***@{domain}"


def _origin(value: str) -> str:
    return value.rstrip("/")


def _tail(raw: bytes, limit: int = 400) -> str:
    text = raw[-limit:].decode("utf-8", "replace")
    return " ".join(text.split())


@dataclass
class Response:
    status: int
    headers: object
    body: bytes
    url: str

    def header(self, name: str, default: str = "") -> str:
        value = self.headers.get(name)
        return default if value is None else str(value)

    def header_all(self, name: str) -> list[str]:
        return [str(v) for v in (self.headers.get_all(name) or [])]

    def json(self):
        return json.loads(self.body.decode("utf-8", "replace"))

    @property
    def location(self) -> str:
        return self.header("location")


class Client:
    """Small HTTP/1.1 client with a per-host cookie jar.

    The standard library is deliberate: no new runtime dependency, and
    `read1()` gives the byte-arrival behaviour L1 needs to measure first-byte
    latency and silence on an SSE stream.
    """

    def __init__(self, timeout: float = 30.0, insecure: bool = False) -> None:
        self.timeout = timeout
        self._cookies: dict[str, dict[str, str]] = {}
        context = ssl.create_default_context()
        if insecure:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        self._context = context

    def cookie(self, netloc: str, name: str) -> str:
        return self._cookies.get(netloc.lower(), {}).get(name, "")

    def remember(self, netloc: str, name: str, value: str) -> None:
        jar = self._cookies.setdefault(netloc.lower(), {})
        if value:
            jar[name] = value
        else:
            jar.pop(name, None)

    def _learn(self, netloc: str, response) -> None:
        for line in response.headers.get_all("Set-Cookie") or []:
            head = line.split(";", 1)[0]
            name, separator, value = head.partition("=")
            if not separator:
                continue
            self.remember(netloc, name.strip(), value.strip())

    def _connection(self, parts):
        host = parts.hostname
        if not host:
            raise SessionError(f"URL has no host: {parts.geturl()}")
        port = parts.port or (443 if parts.scheme == "https" else 80)
        if parts.scheme == "https":
            return HTTPSConnection(host, port, timeout=self.timeout,
                                   context=self._context)
        return HTTPConnection(host, port, timeout=self.timeout)

    def open(self, method: str, url: str, *, headers: dict | None = None,
             body: bytes | None = None, timeout: float | None = None):
        """Send a request and return an open response for streaming.

        Redirects are never followed here: a 3xx is a fact the caller has to
        see, and following one could carry a cookie to the wrong host.
        """
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            raise SessionError(f"unsupported URL scheme: {parts.scheme!r}")
        netloc = parts.netloc.lower()
        request_headers = {
            "User-Agent": "chatshare-acceptance/1.0",
            # Identity so an SSE body reaches the parser uncompressed.  The
            # browser negotiates br/gzip; this client needs the bytes.
            "Accept-Encoding": "identity",
            "Connection": "close",
        }
        if not headers or "host" not in {k.lower() for k in headers}:
            request_headers["Host"] = netloc
        if headers:
            request_headers.update(headers)
        jar = self._cookies.get(netloc, {})
        if jar and not any(k.lower() == "cookie" for k in request_headers):
            request_headers["Cookie"] = "; ".join(
                f"{name}={value}" for name, value in sorted(jar.items()))
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        connection = self._connection(parts)
        if timeout is not None:
            connection.timeout = timeout
        try:
            connection.request(method, path, body=body, headers=request_headers)
            raw = connection.getresponse()
        except (OSError, HTTPException) as error:
            connection.close()
            raise SessionError(
                f"{method} {parts.netloc}{parts.path} failed: "
                f"{type(error).__name__}") from error
        self._learn(netloc, raw)
        return connection, raw, parts.geturl()

    def request(self, method: str, url: str, *, headers: dict | None = None,
                body: bytes | None = None, timeout: float | None = None) -> Response:
        connection, raw, absolute = self.open(
            method, url, headers=headers, body=body, timeout=timeout)
        try:
            data = raw.read()
        finally:
            connection.close()
        return Response(raw.status, raw.headers, data, absolute)

    def stream(self, method: str, url: str, *, headers: dict | None = None,
               body: bytes | None = None, timeout: float | None = None):
        """Return `(connection, response, url)` for a body read with `read1`."""
        return self.open(method, url, headers=headers, body=body, timeout=timeout)


@dataclass
class SeatSession:
    """One real seat pass plus what is needed to address the chat host."""

    site_base: str
    mirror_base: str
    mirror_host: str
    seat_pass: str = field(repr=False)
    binding: str = ""
    entitlement_id: str = ""
    account_hint: str = ""
    client: Client = field(repr=False, default=None)

    def __post_init__(self) -> None:
        if self.client is None:
            self.client = Client()

    def mirror_url(self, path: str) -> str:
        return f"{self.mirror_base}/{path.lstrip('/')}"

    def cookie_header(self) -> str:
        return f"{seats.COOKIE}={self.seat_pass}"

    def mirror_headers(self, extra: dict | None = None) -> dict:
        headers = {
            "Host": self.mirror_host,
            "Cookie": self.cookie_header(),
            "Accept": "application/json",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Origin": self.mirror_base,
            "Referer": self.mirror_base + "/",
            "Sec-Fetch-Site": "same-origin",
        }
        if self.binding:
            # The document generated this value; managed sessions reject a
            # write without it with 409 document_upgrade_required.  It is not a
            # secret, but it is per document, so it cannot be derived from the
            # pass alone by a client without the document.
            headers["x-chatshare-binding"] = self.binding
        if extra:
            headers.update(extra)
        return headers

    def request(self, method: str, path: str, *, extra: dict | None = None,
                body: bytes | None = None, timeout: float | None = None) -> Response:
        headers = self.mirror_headers(extra)
        if body is not None and not any(k.lower() == "content-type" for k in headers):
            headers["Content-Type"] = "application/json"
        return self.client.request(method, self.mirror_url(path),
                                   headers=headers, body=body, timeout=timeout)

    def stream(self, method: str, path: str, *, extra: dict | None = None,
               body: bytes | None = None, timeout: float | None = None):
        headers = self.mirror_headers(extra)
        if body is not None and not any(k.lower() == "content-type" for k in headers):
            headers["Content-Type"] = "application/json"
        return self.client.stream(method, self.mirror_url(path),
                                  headers=headers, body=body, timeout=timeout)


def _json(response: Response, what: str):
    try:
        return response.json()
    except (ValueError, UnicodeError) as error:
        raise SessionError(
            f"{what} did not answer JSON (status={response.status}, "
            f"tail={_tail(response.body)!r})") from error


def _csrf(value: dict) -> str:
    token = value.get("csrf_token") if isinstance(value, dict) else ""
    if not isinstance(token, str) or not token:
        raise SessionError("session answer carried no csrf token")
    return token


def _active_entitlement(items: list) -> dict | None:
    now = time.time()
    for item in items:
        if not isinstance(item, dict) or item.get("status") != "active":
            continue
        expires = item.get("expires_at")
        if isinstance(expires, (int, float)) and expires <= now:
            continue
        if item.get("id"):
            return item
    return None


def acquire(timeout: float | None = None) -> SeatSession:
    """Log in, redeem an entry ticket, and return a seat pass.

    Every failure names the stage.  This is intentionally not a browser
    fallback: if the pass cannot be obtained over HTTP, L1 must fail loudly
    rather than quietly becoming browser E2E.
    """
    missing = missing_env()
    if missing:
        raise SkipSession("missing env: " + ", ".join(missing))

    site = _origin(os.environ["MIRROR_E2E_BASE"])
    mirror = _origin(os.environ["MIRROR_E2E_MIRROR"])
    email = os.environ["MIRROR_E2E_EMAIL"]
    password = os.environ["MIRROR_E2E_PASSWORD"]
    insecure = os.environ.get("MIRROR_E2E_INSECURE") == "1"
    client = Client(timeout=timeout or float(os.environ.get("MIRROR_E2E_TIMEOUT", "30")),
                    insecure=insecure)
    site_host = os.environ.get("MIRROR_E2E_SITE_HOST") or urlsplit(site).netloc
    mirror_host = os.environ.get("MIRROR_E2E_HOST") or urlsplit(mirror).netloc
    if not mirror_host:
        raise SessionError("MIRROR_E2E_MIRROR has no host")

    # 1. A session cookie and the CSRF token the write routes require.
    response = client.request("GET", f"{site}/api/session", headers={
        "Host": site_host, "Accept": "application/json"})
    if response.status != 200:
        raise SessionError(
            f"site /api/session status={response.status} "
            f"location={response.location!r}")
    csrf = _csrf(_json(response, "site /api/session"))

    # 2. Password login.  The code path is not used here on purpose: the
    # acceptance identity is expected to have a password, and a mailed code
    # would make the layer depend on mailbox state.
    body = json.dumps({"email": email, "password": password}).encode()
    response = client.request("POST", f"{site}/api/auth/login", body=body, headers={
        "Host": site_host,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": site,
        "Referer": site + "/login",
        "x-csrf-token": csrf,
    })
    if response.status != 200:
        try:
            code = _json(response, "site login").get("error", "")
        except SessionError:
            code = ""
        raise SessionError(
            f"site login failed status={response.status} error={code!r} "
            f"account={mask_email(email)}")
    csrf = _csrf(_json(response, "site login"))

    # 3. An active entitlement is the only thing that can issue a ticket.
    response = client.request("GET", f"{site}/api/entitlements", headers={
        "Host": site_host, "Accept": "application/json"})
    if response.status != 200:
        raise SessionError(f"site /api/entitlements status={response.status}")
    document = _json(response, "site /api/entitlements")
    items = document.get("entitlements") if isinstance(document, dict) else None
    if not isinstance(items, list):
        raise SessionError("site /api/entitlements answer has no entitlements list")
    entitlement = _active_entitlement(items)
    if entitlement is None:
        states = ", ".join(
            f"{item.get('tier', '?')}:{item.get('status', '?')}"
            for item in items if isinstance(item, dict)) or "none"
        raise SessionError(
            f"no active entitlement for {mask_email(email)} (states={states}); "
            "acceptance needs an account that can enter the chat")
    entitlement_id = str(entitlement["id"])

    # 4. Ask the site for a one-time entry ticket.  The redirect target is
    # what the browser would follow; the ticket is redeemed server-side.
    response = client.request(
        "POST", f"{site}/api/entitlements/{entitlement_id}/entry",
        body=b"{}", headers={
            "Host": site_host,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": site,
            "Referer": site + "/dashboard",
            "x-csrf-token": csrf,
        })
    if response.status != 200:
        raise SessionError(
            f"site entry status={response.status} tail={_tail(response.body)!r}")
    entry = _json(response, "site entry")
    entry_url = entry.get("entry_url") if isinstance(entry, dict) else ""
    if not isinstance(entry_url, str) or not entry_url:
        raise SessionError("site entry answer carried no entry_url")
    parts = urlsplit(entry_url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SessionError(f"entry_url is not absolute HTTP(S): {entry_url!r}")
    # The control plane often returns an internal origin.  The ticket is a
    # query value and is redeemed server-to-server, so the public chat origin
    # is the correct place to present it; keeping the internal host would make
    # a laptop test fail for a routing reason that is not under test.
    rewritten = parts.netloc.lower() != urlsplit(mirror).netloc.lower()
    if rewritten:
        entry_url = f"{mirror}{parts.path}" + (f"?{parts.query}" if parts.query else "")

    # 5. Redeem the ticket.  The mirror sets the signed seat pass here.
    response = client.request("GET", entry_url, headers={
        "Host": mirror_host,
        "Accept": "text/html,application/xhtml+xml",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
    }, timeout=float(os.environ.get("MIRROR_E2E_ENTRY_TIMEOUT", "20")))
    if response.status != 200:
        raise SessionError(
            f"mirror /enter status={response.status} "
            f"tail={_tail(response.body)!r}")
    seat_pass = client.cookie(urlsplit(mirror).netloc, seats.COOKIE)
    if not seat_pass:
        raise SessionError("mirror /enter returned 200 but set no seat pass")

    # 6. Load the document once.  Managed sessions put the per-document binding
    # into the HTML; a write without it is refused with 409.  This GET also
    # proves the pass is honoured before any check spends a generation.
    session = SeatSession(
        site_base=site,
        mirror_base=mirror,
        mirror_host=mirror_host,
        seat_pass=seat_pass,
        entitlement_id=entitlement_id,
        account_hint=mask_email(email),
        client=client,
    )
    document = session.request("GET", "/", extra={
        "Accept": "text/html,application/xhtml+xml",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
    }, timeout=float(os.environ.get("MIRROR_E2E_DOCUMENT_TIMEOUT", "45")))
    if document.status != 200:
        raise SessionError(
            f"mirror / with seat status={document.status} "
            f"tail={_tail(document.body)!r}")
    match = _BINDING.search(document.body.decode("utf-8", "replace"))
    if match:
        session.binding = match.group(1)
    return session


def describe(session: SeatSession) -> str:
    """One line for the operator, with no credential in it."""
    return (f"site={session.site_base} mirror={session.mirror_base} "
            f"host={session.mirror_host} account={session.account_hint} "
            f"entitlement={session.entitlement_id} "
            f"binding={'present' if session.binding else 'absent'}")
