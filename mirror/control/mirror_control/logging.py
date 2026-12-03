"""Metadata-only event contract. Bodies and credentials never belong here."""

from __future__ import annotations

import contextvars
import json
import re
import secrets
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from queue import Empty, Full, Queue
from urllib.parse import unquote

EVENTS = {
    "ingress": ("http.request", "http.response"),
    "auth": (
        "login.ok",
        "login.fail",
        "session.revoke",
        "admin.login",
        "admin.login_fail",
    ),
    "seat": ("seat.enter", "seat.release", "seat.refuse", "seat.reclaim"),
    "http": ("upstream.open", "upstream.redirect", "upstream.copy"),
    "response": ("response.decode_failed",),
    "transport": ("transport.open_timing", "transport.pool_holder"),
    "upstream": ("upstream.request", "upstream.response", "upstream.refresh_token"),
    "quota": ("work.quota_snapshot",),
    "history": ("history.sidebar_projection",),
    "send": (
        "send.start",
        "send.first_byte",
        "send.complete",
        "send.fail",
        "send.cancel",
    ),
    "ws": ("ws.open", "ws.close", "ws.refuse", "ws.upstream_close"),
    "health": ("health.probe", "health.classify", "health.skip"),
    "candy": (
        "candy.start",
        "candy.answer",
        "candy.unknown",
        "candy.skip",
        "candy.error",
    ),
    "job": (
        "job.enqueue",
        "job.claim",
        "job.done",
        "job.fail",
        "job.cancel",
        "job.retry",
    ),
    "admin": ("admin.action",),
    "order": ("order.create", "order.paid", "order.refund", "order.callback"),
    "security": ("security.deny", "security.csrf", "security.secret_leak_blocked"),
    "system": ("system.start", "system.heartbeat", "system.purge"),
}
ERRORS = {
    "policy",
    "seat",
    "capacity",
    "origin",
    "decode",
    "request",
    "network_proxy",
    "auth_session",
    "cf_challenge",
    "rate_limit",
    "upstream_5xx",
    "timeout",
    "quota",
    "invalid_request",
    "internal",
    "unknown",
    "",
}
SECRET = re.compile(
    r"sk-|bearer\s|__secure-next-auth|oai-did\s*=|seat\s*=|"
    r"(?:token|cookie|password|session[_ -]?id|seat[_ -]?pass|prompt|answer|st|rt)"
    r'["\s]*[:=]|eyJ[A-Za-z0-9_-]{12,}\.',
    re.I,
)
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
TRACE = re.compile(r"^[0-9a-f]{16}$")


def log_safe(value: object, limit: int = 300) -> str:
    raw = str(value)
    # Inspect before truncation, including URL/JSON escaped variants.
    decoded = raw
    for _ in range(3):
        decoded = unquote(decoded)
        decoded = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m[1], 16)), decoded)
        decoded = decoded.replace('\\"', '"')
    if SECRET.search(CONTROL.sub("", decoded)):
        return "[redacted]"
    return CONTROL.sub("", raw)[:limit]


def safe_path(path: str) -> str:
    path = path.split("?", 1)[0]
    # Never log a URL-carried authentication value or arbitrary opaque path segment.
    path = re.sub(r"/(?:reset|verify|token|session)/[^/]+", "/[redacted]", path)
    path = re.sub(r"/[A-Za-z0-9_.=-]{48,}", "/[id]", path)
    return log_safe(path, 240)


def classify(
    *,
    status: int = 0,
    challenge: bool = False,
    timeout: bool = False,
    network: bool = False,
    quota: bool = False,
    internal: bool = False,
    retry_after: bool = False,
) -> str:
    if quota:
        return "quota"
    if timeout:
        return "timeout"
    if network:
        return "network_proxy"
    if challenge:
        return "cf_challenge"
    if status == 429 or retry_after:
        return "rate_limit"
    if status in (401, 403):
        return "auth_session"
    if status >= 500:
        return "upstream_5xx"
    if 400 <= status < 500:
        return "invalid_request"
    return "internal" if internal else "unknown"


@dataclass
class Trace:
    trace_id: str = field(default_factory=lambda: secrets.token_hex(8))
    request_id: str = ""
    seq: int = 0

    def next(self) -> int:
        self.seq += 1
        return self.seq


current_trace: contextvars.ContextVar[Trace | None] = contextvars.ContextVar(
    "trace", default=None
)


@dataclass(frozen=True)
class Event:
    source: str
    category: str
    event: str
    ok: int = 1
    at: int = field(default_factory=lambda: int(time.time()))
    trace_id: str = ""
    request_id: str = ""
    error_class: str = ""
    error_raw: str = ""
    email: str = ""
    ip: str = ""
    account_id: str = ""
    seat: str = ""
    slot_id: str = ""
    method: str = ""
    path: str = ""
    status: int = 0
    upstream_status: int = 0
    duration_ms: int = 0
    detail: str = ""
    seq: int = 0

    def __post_init__(self):
        if self.source not in (
            "site",
            "mirror",
            "worker",
        ) or self.event not in EVENTS.get(self.category, ()):
            raise ValueError("invalid event")
        if self.error_class not in ERRORS or self.ok not in (0, 1):
            raise ValueError("invalid result")
        if self.trace_id and not TRACE.fullmatch(self.trace_id):
            raise ValueError("invalid trace")
        for key, value in asdict(self).items():
            if isinstance(value, str):
                safe = (
                    safe_path(value)
                    if key == "path"
                    else log_safe(value, 120 if key == "error_raw" else 300)
                )
                object.__setattr__(self, key, safe)
            elif type(value) not in (int, bool) or value < 0 or value > 2**63 - 1:
                raise ValueError("invalid numeric metadata")


@dataclass(frozen=True)
class Span:
    at: int
    trace_id: str
    seq: int
    hop: str
    phase: str
    status: int = 0
    duration_ms: int = 0
    error_class: str = ""
    error_raw: str = ""
    detail: str = ""

    def __post_init__(self):
        if not TRACE.fullmatch(self.trace_id) or self.hop not in (
            "carpool",
            "mirror",
            "upstream",
            "stream",
            "worker",
        ):
            raise ValueError("invalid span")
        if (
            self.phase
            not in ("connect", "request", "headers", "body", "stream", "parse")
            or self.error_class not in ERRORS
        ):
            raise ValueError("invalid span phase")
        if any(
            type(getattr(self, k)) is not int
            or getattr(self, k) < 0
            or getattr(self, k) > 2**63 - 1
            for k in ("at", "seq", "status", "duration_ms")
        ):
            raise ValueError("invalid span number")
        for key in ("detail", "error_raw"):
            object.__setattr__(
                self,
                key,
                log_safe(getattr(self, key), 120 if key == "error_raw" else 300),
            )


def event(category: str, name: str, **kwargs) -> Event:
    ctx = current_trace.get() or Trace()
    kwargs.setdefault("trace_id", ctx.trace_id)
    kwargs.setdefault("request_id", ctx.request_id)
    kwargs.setdefault("seq", ctx.next())
    if category in ("health", "candy", "job"):
        ctx.next()  # Reserve the following sequence for its mandatory span.
    return Event(
        category=category, event=name, source=kwargs.pop("source", "site"), **kwargs
    )


def write_on(conn, rows: list[Event | Span]) -> None:
    rows = list(rows)
    rows.extend(
        Span(
            r.at,
            r.trace_id,
            r.seq + 1,
            "worker" if r.source == "worker" else "carpool",
            "request",
            r.status,
            r.duration_ms,
            r.error_class,
            r.error_raw,
            r.detail,
        )
        for r in tuple(rows)
        if isinstance(r, Event)
        and r.source != "mirror"
        and r.trace_id
        and r.category in ("health", "candy", "job")
    )
    for cls, table in ((Event, "log_events"), (Span, "log_spans")):
        values = [asdict(row) for row in rows if isinstance(row, cls)]
        if values:
            keys = list(values[0])
            conn.executemany(
                f"INSERT INTO {table} ({','.join(keys)}) VALUES ({','.join('?' for _ in keys)})",
                [tuple(v[k] for k in keys) for v in values],
            )
    blocked = [r for r in rows if "[redacted]" in asdict(r).values()]
    for row in blocked:
        marker = Event(
            source="site",
            category="security",
            event="security.secret_leak_blocked",
            ok=0,
            trace_id=row.trace_id,
            error_class="invalid_request",
            at=row.at,
        )
        write_on(conn, [marker])


def stdout(row: Event | Span) -> None:
    data = asdict(row)
    print(
        json.dumps(
            {
                "ts": row.at,
                "trace": row.trace_id,
                "cat": data.get("category", "span"),
                "evt": data.get("event", "span"),
                **data,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )


class Writer:
    """Bounded queue, <=200ms batch interval. Transactional events use sync_on."""

    def __init__(self, db):
        self.db = db
        self.queue: Queue = Queue(10000)
        self.stop = threading.Event()
        self.thread = None
        self.cursors = {}
        self.pending = []
        self.flush_lock = threading.Lock()
        self.failures = 0
        self.rejected = 0

    def start(self):
        self.cursors = self.db.read_now(
            lambda c: {
                table: c.execute(f"SELECT COALESCE(MAX(id),0) FROM {table}").fetchone()[
                    0
                ]
                for table in ("log_events", "log_spans")
            }
        )
        self.thread = threading.Thread(
            target=self._run, daemon=True, name="metadata-writer"
        )
        self.thread.start()

    def submit(self, row):
        try:
            self.queue.put_nowait(row)
        except Full:
            self.rejected += 1
            print('{"evt":"log.queue_full"}', file=sys.stderr)
            return False
        return True

    def flush(self):
        with self.flush_lock:
            while len(self.pending) < 100:
                try:
                    self.pending.append(self.queue.get_nowait())
                except Empty:
                    break
            if self.pending:
                try:
                    self.db.write_now(lambda c: write_on(c, self.pending))
                except Exception:
                    self.failures += 1
                    raise
                self.pending.clear()

    def emit_committed(self):
        # Read committed rows, including synchronous audit/money/security writes.
        # Printing inside write_on would leak rolled-back transactions to stdout.
        for cls, table in ((Event, "log_events"), (Span, "log_spans")):
            while True:
                rows = self.db.read_now(
                    lambda c: [
                        dict(r)
                        for r in c.execute(
                            f"SELECT * FROM {table} WHERE id>? ORDER BY id LIMIT 100",
                            (self.cursors.get(table, 0),),
                        )
                    ]
                )
                if not rows:
                    break
                for row in rows:
                    cursor = row.pop("id")
                    stdout(cls(**row))
                    self.cursors[table] = cursor

    def _run(self):
        try:
            while not self.stop.wait(0.2):
                try:
                    while self.pending or not self.queue.empty():
                        self.flush()
                    self.emit_committed()
                except Exception:
                    print('{"evt":"log.write_failed"}', file=sys.stderr)
        finally:
            self.db.close()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=6)
        while self.pending or not self.queue.empty():
            self.flush()
        self.emit_committed()
