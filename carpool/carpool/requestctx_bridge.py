"""The request number of the request being served in control, if any."""
from .logging import current_trace


def current() -> str:
    ctx = current_trace.get()
    return (ctx.request_id if ctx else "") or ""
