"""Cookie handling.

Outbound, our bundle is authoritative and the browser's cookies are ignored
entirely. That is deliberate: it keeps the presented session deterministic and
stops a user smuggling state out of the pool.

Inbound, upstream sets cookies for `chatgpt.com`. A browser sitting on our origin
would silently discard those, so the `Domain` attribute is removed. Removing it
is also sufficient for the `__Host-` prefix (which forbids `Domain` outright),
so no attribute renaming is needed.
"""
from __future__ import annotations

import math
import threading
import time
import re
from email.utils import parsedate_to_datetime
from http.cookies import SimpleCookie
from urllib.parse import urlsplit


def sensitive_name(name: str) -> bool:
    """Keep auth/risk families server-side without removing runtime cookies."""
    lowered = name.lower()
    normalized = re.sub(r"[-_.]", "", lowered)
    return (lowered in {"cf_clearance", "__cf_bm", "_cfuvid"}
            or any(family in normalized for family in
                   ("sessiontoken", "accesstoken", "refreshtoken", "idtoken")))


def domain_stripped(set_cookie: str) -> str:
    """Drop the Domain attribute, keep everything else.

    Returns the header unchanged when there is nothing to drop, so the common
    case costs nothing.
    """
    if "domain=" not in set_cookie.lower():
        return set_cookie
    pieces = set_cookie.split(";")
    head = pieces[0].strip()
    attrs = [a.strip() for a in pieces[1:]]
    kept = [a for a in attrs if a and not a.lower().startswith("domain=")]
    return "; ".join([head, *kept])


def name_of(set_cookie: str) -> str:
    return set_cookie.split("=", 1)[0].strip()


def value_of(set_cookie: str) -> str:
    head = set_cookie.split(";", 1)[0]
    return head.split("=", 1)[1].strip() if "=" in head else ""


class Jar:
    """The cookies we send upstream: the harvested bundle plus anything upstream
    has set since.

    One account, therefore one jar. The lock is not about concurrency cleverness
    — it is because `learn` can be called from several in-flight streams and a
    half-written dict is a session that fails in a way nobody can explain later.
    """

    def __init__(self, cookies: dict[str, str], origin: str = "https://chatgpt.com/",
                 expires: dict[str, float] | None = None) -> None:
        self._host = urlsplit(origin).hostname or ""
        self._cookies = dict(cookies)
        self._lock = threading.Lock()
        self._expires: dict[str, float] = dict(expires or {})
        if any(k not in self._cookies or isinstance(v, bool) or
               not isinstance(v, (int, float)) or not math.isfinite(v)
               for k, v in self._expires.items()):
            raise ValueError("invalid cookie expiry")
        self._expire()

    def header(self, overrides: dict[str, str] | None = None) -> str:
        """The Cookie header, optionally with some values replaced.

        `overrides` is how the identity layer guarantees that the `oai-did`
        cookie and the `oai-device-id` header name the same device: the profile
        is the authority for the id, and the harvested bundle may carry an older
        one. Values are never logged from here.
        """
        with self._lock:
            self._expire()
            merged = dict(self._cookies)
            for name, value in (overrides or {}).items():
                if value:
                    merged[name] = value
                else:
                    merged.pop(name, None)
            return "; ".join(f"{k}={v}" for k, v in merged.items() if v)

    def _expire(self) -> None:
        for name, deadline in list(self._expires.items()):
            if deadline <= time.time():
                self._cookies.pop(name, None)
                self._expires.pop(name, None)

    def learn(self, set_cookies: list[str], origin: str = "https://chatgpt.com/") -> None:
        """Publish one response atomically; a new session replaces its entire family.

        This account jar serves root-scoped ChatGPT cookies only. Reject cookies
        for unrelated domains or narrower paths instead of widening their scope.
        """
        host = urlsplit(origin).hostname or ""
        updates = {}
        for raw in set_cookies:
            parsed = SimpleCookie()
            try:
                parsed.load(raw)
            except Exception:
                continue
            for name, cookie in parsed.items():
                domain = cookie["domain"].lstrip(".").lower()
                if domain and not (host == domain or host.endswith("." + domain)):
                    continue
                if domain and domain != self._host:
                    continue
                if not domain and host != self._host:
                    continue
                default_path = urlsplit(origin).path.rsplit("/", 1)[0] or "/"
                if (cookie["path"] or default_path) != "/":
                    continue
                expires = None
                try:
                    if cookie["max-age"]:
                        expires = time.time() + int(cookie["max-age"])
                    elif cookie["expires"]:
                        expires = parsedate_to_datetime(cookie["expires"]).timestamp()
                except (ValueError, TypeError, OverflowError):
                    continue
                updates[name] = (cookie.value, expires)
        with self._lock:
            if any("session-token" in name.lower() for name in updates):
                for name in list(self._cookies):
                    if "session-token" in name.lower():
                        self._cookies.pop(name, None)
                        self._expires.pop(name, None)
            for name, (value, expires) in updates.items():
                if not value or (expires is not None and expires <= time.time()):
                    self._cookies.pop(name, None)
                    self._expires.pop(name, None)
                else:
                    self._cookies[name] = value
                    if expires is None:
                        self._expires.pop(name, None)
                    else:
                        self._expires[name] = expires

    def get(self, name: str) -> str:
        """One cookie's value, without copying the whole bundle per request."""
        with self._lock:
            self._expire()
            return self._cookies.get(name, "")

    def snapshot(self) -> dict[str, str]:
        with self._lock:
            self._expire()
            return dict(self._cookies)

    def expiry_snapshot(self) -> dict[str, float]:
        with self._lock:
            self._expire()
            return dict(self._expires)
