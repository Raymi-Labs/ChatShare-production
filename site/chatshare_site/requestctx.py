"""The request number of the request being served, readable from any layer.

Set by the site's middleware for every HTTP request; background work (the
reconciliation loop) has none and gets a fresh number per outgoing call.
"""
import contextvars

from .tracecontext import REQUEST_ID, new_request_id

_current: contextvars.ContextVar[str] = contextvars.ContextVar('chatshare_request_id', default='')


def set_request_id(value: str):
    return _current.set(value)


def reset(token) -> None:
    _current.reset(token)


def current_request_id() -> str:
    value = _current.get()
    return value if REQUEST_ID.fullmatch(value or '') else new_request_id()


def peek() -> str:
    """The current number without minting one (for rendering and logs)."""
    return _current.get()
