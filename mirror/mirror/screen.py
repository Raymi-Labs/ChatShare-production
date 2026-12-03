"""What we take back out of upstream's responses before the browser sees them.

Two things, and neither of them is identity *display*.

**The bearer token.** The frontend would otherwise hold the account's real
access token, and from devtools a passenger could call the API directly as the
owner — which would make every gate built on top of this bypassable. It is
replaced with a JWT-shaped stand-in, and the real one is stamped on by the gate
(`upstream.Gate`), which is the only place it is ever used.

**Our egress address.** Upstream echoes it back inside the session description it
renders into the page (`statsigContext.ip`, `cfConnectingIp`). That is the
operator's infrastructure, not something a passenger has any business reading.

V3-1 — identity projection, a synthetic name, email and user id in place of the
account's — was **cancelled**. The account's display name is rendered into the
home page's greeting *by upstream*, and no endpoint we can reach returns it, so
the only way to hide it was to learn it out of the markup and replace it
everywhere: a rule with a hole in it, and the hole opens silently, which is
exactly what happened. The owner's name, email and ids now pass through
**untouched**. What protects the account is feature gating and session isolation,
not obscuring a name.

The stand-in token has to be *shaped*, not blank: a blank one reads to the
frontend as "logged out", and one it cannot parse invites retry loops — it reads
`exp` off the JWT to decide when to refresh. It also has to carry the real
token's identity claims: the page compares the bearer's `user_id` against its
own authenticated user before sending some requests, and a bare `iss/sub/iat/exp`
stand-in makes that comparison fail locally, with no request ever leaving
(measured 2026-10-18: the hosted-widget fetch aborts and the app area reads
「无法打开 应用」).
"""
from __future__ import annotations

import base64
import json
import re
import time
from typing import Callable

# Credential fields are removed at the mandatory response boundary.
TOKEN_KEYS = (
    "accessToken", "sessionToken", "refreshToken", "idToken",
    "access_token", "session_token", "refresh_token", "id_token",
    "cf_clearance", "__cf_bm", "_cfuvid",
)

# Where our own egress is described. Two shapes, both measured on the live page:
# a plain `"ip":"…"`, and the JSON-serialised-into-a-string form `\"ip\":\"…\"`
# — which is the one the page actually carries, because `statsigContext` arrives
# as an escaped blob inside the bootstrap. Keying on the plain form alone misses
# the real one.
_IP_KEYS = "ip|cfConnectingIp|ipAddress"
_IP_PLAIN = re.compile(rf'("(?:{_IP_KEYS})"\s*:\s*")[^"]*(")')
_IP_ESCAPED = re.compile(rf'(\\"(?:{_IP_KEYS})\\"\s*:\s*\\")[^"\\]*(\\")')

# Cheap needles for the gate in front of the work. A body carrying none of these
# is passed through without ever being decoded.
_IP_NEEDLES = ("cfConnectingIp", "ipAddress", '"ip"')


# The claim namespace the official frontend reads identity out of. Copying only
# these fields (never the signature) is what makes the stand-in pass the page's
# own identity check — see `stand_in_token`.
_AUTH_CLAIM = "https://api.openai.com/auth"
_IDENTITY_CLAIMS = (
    "account_id", "chatgpt_account_id", "account_user_id",
    "chatgpt_account_user_id", "user_id", "chatgpt_user_id",
)


def _jwt_payload(token: str) -> dict:
    """The payload of a JWT, or `{}` when the string is not one.

    The token a slot export carries is sometimes empty and tests use arbitrary
    strings, so every failure mode has to land on the same answer: no claims.
    """
    try:
        segment = token.split(".")[1]
        segment += "=" * (-len(segment) % 4)
        payload = json.loads(base64.urlsafe_b64decode(segment))
    except (ValueError, IndexError, TypeError, UnicodeDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _identity_claims(token: str) -> dict:
    """The identity fields the frontend compares against, from a real token."""
    auth = _jwt_payload(token).get(_AUTH_CLAIM)
    if not isinstance(auth, dict):
        return {}
    return {key: auth[key] for key in _IDENTITY_CLAIMS
            if isinstance(auth.get(key), str) and auth[key]}


def stand_in_token(account_id: str, now: int, ttl: int = 6 * 3600,
                   identity: dict | None = None) -> str:
    """A JWT-shaped stand-in for the access token.

    The signature is meaningless: the only thing that ever reads this string is
    our own frontend, and the gate replaces it before any request leaves.
    **The claims are not meaningless any more.** The official frontend refuses
    to send a request when `Authorization`'s `user_id` does not match the
    authenticated user it has in its own store (`eI` in chunk 204542, measured
    2026-10-18): the request aborts with "The authenticated account changed
    before the request could be sent." and the app area reads 「无法打开 应用」
    with **zero network requests**. A stand-in carrying only `iss/sub/iat/exp`
    fails that check on every request that passes `expectedIdentity` — the
    hosted-widget HTML fetch is one. So the real token's identity claims are
    copied in, and nothing else is.
    """
    def part(payload: dict) -> str:
        raw = json.dumps(payload, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    header = part({"alg": "RS256", "typ": "JWT"})
    claims = {"iss": "chatshare", "sub": f"user-{account_id[:20]}",
              "iat": now, "exp": now + ttl}
    if identity:
        claims[_AUTH_CLAIM] = dict(identity)
    body = part(claims)
    return f"{header}.{body}.chatshare"


class Screener:
    """Takes the token and the egress address back out of a response body."""

    def __init__(self, real_token: str | Callable[[], str], account_id: str, secrets_of=None) -> None:
        # **不依赖真实 token 是否存在。** 空初始 token（槽位导出就是这样）不代表
        # 响应里没有凭据字段；按字段名脱敏必须始终成立。传函数是为了让 token
        # 刷新之后替换的仍然是**当前**那一枚。
        self._token_of = (real_token if callable(real_token)
                          else (lambda: real_token))
        self._account_id = account_id
        self._known_tokens: set[str] = set()
        self._secrets_of = secrets_of
        self._token_keys = re.compile(
            r'(["\'])(?P<key>' + "|".join(TOKEN_KEYS) + r')\1(\s*:\s*)(["\'])[^"\']*\4'
        )
        # 字段名本身就是针：空 token 时也要能识别出「这个响应有凭据字段」。
        self._needles = (*TOKEN_KEYS, *_IP_NEEDLES)
        # The stand-in's identity claims are derived from the **current** real
        # token, memoised by the token string: a refresh keeps the same user and
        # therefore the same stand-in, while a genuinely different token (another
        # account) recomputes. Decoding on every scrubbed body would be wasted
        # work, and `stand_in` is called once per body.
        self._identity_token: str | None = None
        self._identity: dict = {}
        self._current()

    def _current(self) -> str:
        try:
            value = str(self._token_of() or "")
            if value:
                self._known_tokens.add(value)
            if self._secrets_of is not None:
                self._known_tokens.update(v for v in self._secrets_of() if v)
            return value
        except Exception:                              # noqa: BLE001
            return ""

    def stand_in(self) -> str:
        """Stable within the hour, so the frontend never sees it churn."""
        token = self._current()
        if token != self._identity_token:
            self._identity_token = token
            self._identity = _identity_claims(token)
        return stand_in_token(self._account_id, (int(time.time()) // 3600) * 3600,
                              identity=self._identity)

    def needs_work(self, text: str) -> bool:
        """Cheap gate: most bodies carry neither, and skip everything below."""
        if "\\u" in text or any(needle in text for needle in self._needles):
            return True
        token = self._current()
        return any(known in text for known in self._known_tokens)

    def needs_work_bytes(self, raw: bytes) -> bool:
        """Same gate before decoding, so a body that needs no work is never decoded."""
        if b"\\u" in raw or any(needle.encode() in raw for needle in self._needles):
            return True
        token = self._current()
        return any(known.encode() in raw for known in self._known_tokens)

    def needs_work_bytes_binary(self, raw: bytes) -> bool:
        """Credential markers in a body we must not decode.

        `\\u` is a JSON-escape heuristic and has no meaning inside a PNG; using
        it here would refuse honest images. Field names and held tokens do have
        meaning in any body: one that carries either is refused rather than
        decoded, because nothing binary has business carrying them.
        """
        if any(needle.encode() in raw for needle in self._needles):
            return True
        token = self._current()
        return any(known.encode() in raw for known in self._known_tokens)

    def scrub(self, text: str, depth: int = 0) -> str:
        if depth > 12:
            raise ValueError("credential nesting limit")
        # Parse JSON before regex: escaped keys and recursively JSON-encoded
        # strings otherwise bypass field matching. Keep unchanged bodies exact.
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            data = None
        def clean(value):
            if isinstance(value, dict):
                return {k: (self.stand_in() if k in ("accessToken", "access_token") else "")
                        if k in TOKEN_KEYS or k in ("ip", "cfConnectingIp", "ipAddress")
                        else clean(v) for k, v in value.items()}
            if isinstance(value, list):
                return [clean(v) for v in value]
            if isinstance(value, str) and self.needs_work(value):
                return self.scrub(value, depth + 1)
            return value
        if isinstance(data, (dict, list)):
            cleaned = clean(data)
            if cleaned != data:
                text = json.dumps(cleaned, separators=(",", ":"), ensure_ascii=False)
        elif isinstance(data, str) and data != text and self.needs_work(data):
            text = json.dumps(self.scrub(data, depth + 1), ensure_ascii=False)
        else:
            # Supported HTML/JS bootstraps embed JSON in quoted JS strings.
            def embedded(match):
                literal = match.group(0)
                try:
                    decoded = json.loads(literal)
                except ValueError:
                    return literal
                if decoded != text and self.needs_work(decoded):
                    return json.dumps(self.scrub(decoded, depth + 1), ensure_ascii=False)
                return literal
            text = re.sub(r'"(?:[^"\\]|\\.)*"', embedded, text)
        token = self.stand_in()
        real = self._current()
        for known in self._known_tokens:
            text = text.replace(known, token)
        text = self._token_keys.sub(
            lambda m: f'"{m.group("key")}":' + (
                f'"{token}"' if m.group("key").lower() == "accesstoken" else '""'
            ),
            text,
        )
        text = _IP_PLAIN.sub(r"\g<1>\g<2>", text)
        return _IP_ESCAPED.sub(r"\g<1>\g<2>", text)
