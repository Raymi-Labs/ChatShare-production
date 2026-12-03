"""One request number per user action, carried unchanged across every hop.

The public edge generates the number (nginx `$request_id`, 32 lowercase hex) and
sends it three ways at once, so each hop can use whichever it already reads:

* ``X-Request-ID`` — the number itself; this is what pages show and support asks for.
* ``traceparent`` — W3C Trace Context (``00-<trace-id>-<parent-id>-<flags>``) whose
  trace-id *is* the same 32 hex digits, so standard tooling joins on it too.
* ``X-CS-Trace`` — the legacy 16-hex form (the first 16 digits). Kept so rows
  written before v2 and v2 rows can still be joined by prefix.

A hop accepts an inbound number only from a trusted caller (the edge with a
verified client certificate, or an internal call carrying the shared key). From
anyone else it starts a fresh number: a browser must not be able to choose the
identifier that later appears in another user's diagnostics.

This module is copied verbatim into each deployable package (mirror, control,
site) because their container build contexts do not share a source tree.
``tests/test_tracecontext_copies.py`` keeps the copies identical.
"""
from __future__ import annotations

import re
import secrets
from dataclasses import dataclass

REQUEST_ID = re.compile(r"^[0-9a-f]{32}$")
_TRACEPARENT = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_ZERO_TRACE = "0" * 32
_ZERO_SPAN = "0" * 16


def new_request_id() -> str:
    return secrets.token_hex(16)


def new_span_id() -> str:
    span = secrets.token_hex(8)
    return span if span != _ZERO_SPAN else new_span_id()


def legacy_trace(request_id: str) -> str:
    """The 16-hex form older rows and the ``X-CS-Trace`` header use."""
    return request_id[:16]


@dataclass(frozen=True)
class Inbound:
    request_id: str
    parent_span: str
    sampled: bool
    trusted: bool


def parse_traceparent(value: str) -> tuple[str, str, bool] | None:
    match = _TRACEPARENT.fullmatch((value or "").strip().lower())
    if not match:
        return None
    trace, span, flags = match.groups()
    if trace == _ZERO_TRACE or span == _ZERO_SPAN:
        return None
    return trace, span, bool(int(flags, 16) & 1)


def inbound(headers, trusted: bool) -> Inbound:
    """Choose the request number for this hop from case-insensitive ``headers``.

    ``headers`` is any mapping with lower-case keys. Order of preference among
    trusted values: traceparent, then X-Request-ID. Untrusted callers always get
    a fresh number; their traceparent parent span is not adopted either.
    """
    if trusted:
        parsed = parse_traceparent(headers.get("traceparent", ""))
        if parsed:
            return Inbound(parsed[0], parsed[1], parsed[2], True)
        given = (headers.get("x-request-id", "") or "").strip().lower()
        if REQUEST_ID.fullmatch(given) and given != _ZERO_TRACE:
            return Inbound(given, "", True, True)
    return Inbound(new_request_id(), "", True, False)


def traceparent(request_id: str, span_id: str, sampled: bool = True) -> str:
    return f"00-{request_id}-{span_id}-{'01' if sampled else '00'}"


def outbound_headers(request_id: str, span_id: str | None = None) -> dict[str, str]:
    """Headers for a call to another of our own services on behalf of this request."""
    return {
        "x-request-id": request_id,
        "traceparent": traceparent(request_id, span_id or new_span_id()),
        "x-cs-trace": legacy_trace(request_id),
    }


def response_headers(request_id: str) -> list[tuple[bytes, bytes]]:
    """What the browser sees: the number to quote, and the legacy trace form."""
    return [
        (b"x-request-id", request_id.encode()),
        (b"x-cs-trace", legacy_trace(request_id).encode()),
    ]


INTERNAL_HEADERS = ("x-request-id", "traceparent", "tracestate", "x-cs-trace", "x-cs-hop")


def strip(headers: dict) -> dict:
    """Never forward our identifiers to a third party (upstream ChatGPT, payment)."""
    return {k: v for k, v in headers.items() if k.lower() not in INTERNAL_HEADERS}
