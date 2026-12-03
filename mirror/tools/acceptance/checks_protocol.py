"""L1: real production hosts, real seat pass, plain HTTP. No browser.

Each check names the production failure it exists to catch:

  entry-wall          a vhost pointed at the wrong service answers 400 (the
                      nine-hour public outage).  The Host header is explicit.
  entry-document      the pass issued by the real handshake is honoured.
  send-completion     a send returns 200 and a stream that ends with a
                      semantic completion frame.  Raw substring matching is
                      deliberately not used: the app's own parser treats
                      `[DONE]` / `message_stream_complete` inside a text field
                      as content, not completion.
  send-heartbeat      a silent stream carries `: chatshare-keepalive` before an
                      intermediary can close it.
  research-*          the scoped MCP control calls answer 200; a 403 here is
                      what stalled deep research progress.
  policy-denial       a known account-level path is still refused, and with the
                      reason string the product shows.

No assertion reads page body text.

One protocol gap is deliberate and visible: the browser performs a sentinel
`chat-requirements` handshake (prepare -> proof of work -> finalize) before a
send.  The repository does not carry a guessed version of that shape
(`mirror/mirror/candy.py` says so explicitly), so this layer sends the measured
conversation body and lets the upstream say whether the session is sufficient.
If it is not, `send-completion` fails with the upstream status and a
`sentinel_handshake_required` hint rather than pretending the send worked.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import socket
import time
import uuid
from dataclasses import dataclass, field
from http.client import HTTPException

from mirror.app import DONE_MARKERS, SEND_PATH, STREAM_HEARTBEAT_SECONDS
from mirror import research

from . import CheckResult
from .session import SeatSession, SessionError, redact

WALL_DETAIL = "请从 ChatShare 进入聊天"
DENIED_DETAIL = "此功能未包含在当前套餐"
FRAME_SPLIT = re.compile(rb"\r?\n\r?\n")
# One source of truth for the completion markers, so a rename in app.py makes
# this layer fail instead of quietly accepting a truncated stream.
_DONE_TEXT = tuple(marker.decode("utf-8") for marker in DONE_MARKERS)
_DONE_BYTES = DONE_MARKERS[0]


@dataclass
class StreamOutcome:
    """What actually arrived, in a form a failure message can quote."""

    status: int = 0
    content_type: str = ""
    first_byte: float | None = None
    first_byte_at: float | None = None
    total_seconds: float = 0.0
    body_bytes: int = 0
    frames: int = 0
    data_frames: int = 0
    done: str = ""
    stream_error: str = ""
    heartbeats: list[float] = field(default_factory=list)
    max_gap: float = 0.0
    silent_without_heartbeat: float = 0.0
    premature_eof: bool = False
    first_byte_timeout: bool = False
    total_timeout: bool = False
    tail: str = ""
    last_frames: list[str] = field(default_factory=list)
    connection_error: str = ""

    def evidence(self) -> str:
        parts = [
            f"status={self.status}",
            f"content_type={self.content_type or 'none'}",
            f"first_byte={_seconds(self.first_byte)}",
            f"bytes={self.body_bytes}",
            f"frames={self.frames}",
            f"data_frames={self.data_frames}",
            f"done={self.done or 'none'}",
            f"heartbeats={len(self.heartbeats)}",
            f"max_gap={self.max_gap:.1f}s",
        ]
        if self.stream_error:
            parts.append(f"stream_error={self.stream_error}")
        return " ".join(parts)

    def failure_detail(self) -> str:
        parts = [self.evidence()]
        if self.connection_error:
            parts.append(f"error={self.connection_error}")
        if self.first_byte_timeout:
            parts.append("first-byte timeout")
        if self.total_timeout:
            parts.append("total timeout")
        if self.premature_eof:
            parts.append("stream ended without a completion frame")
        if self.last_frames:
            parts.append("last_frames=" + " | ".join(self.last_frames[-6:]))
        if self.tail:
            parts.append(f"tail={self.tail!r}")
        return " ".join(parts)


def _seconds(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.3f}s"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _short_frame(frame: bytes, limit: int = 160) -> str:
    text = frame.decode("utf-8", "replace").replace("\r", "").replace("\n", " ")
    return " ".join(text.split())[:limit]


def _classify(frame: bytes) -> tuple[str, str, bool]:
    """Return (kind, done_marker, error) for one complete SSE frame.

    A comment frame has no `data:` line.  Only a payload that is exactly a
    done marker counts as completion; a marker embedded in a JSON text field
    is content, which is the false positive the first version of this project
    shipped.
    """
    lines = frame.splitlines()
    payloads = []
    for line in lines:
        if line.startswith(b"data:"):
            payloads.append(line[5:].lstrip(b" "))
    if not payloads:
        return ("comment" if any(line.startswith(b":") for line in lines)
                else "other"), "", False
    payload = b"\n".join(payloads).strip()
    if payload == _DONE_BYTES:
        return "data", _DONE_BYTES.decode("utf-8"), False
    try:
        event = json.loads(payload)
    except (ValueError, UnicodeError):
        return "data", "", False
    if not isinstance(event, dict):
        return "data", "", False
    if event.get("type") in _DONE_TEXT:
        return "data", str(event.get("type")), False
    if event.get("error") or event.get("type") == "error":
        # Only the class, never the upstream message: that text can carry
        # private identifiers, and the verdict does not need it.
        error = event.get("error")
        if isinstance(error, dict):
            detail = error.get("code") or error.get("type") or "error event"
        else:
            detail = "error event"
        return "data", "", str(detail)[:80]
    return "data", "", False


def read_stream(session: SeatSession, path: str, body: bytes, *,
                first_byte_timeout: float, total_timeout: float,
                heartbeat_seconds: float) -> StreamOutcome:
    """Read an SSE response while recording arrival times and frame semantics."""
    outcome = StreamOutcome()
    started = time.monotonic()
    deadline = started + total_timeout
    first_byte_deadline = started + first_byte_timeout
    last_chunk = started
    pending_frame = False
    buffer = b""
    connection = None
    try:
        connection, response, _ = session.stream("POST", path, body=body, extra={
            "Accept": "text/event-stream",
            "Content-Type": "application/json",
        }, timeout=min(total_timeout, 60))
        outcome.status = response.status
        outcome.content_type = response.getheader("content-type", "") or ""
        if response.status != 200:
            raw = response.read()
            outcome.body_bytes = len(raw)
            outcome.tail = raw[-600:].decode("utf-8", "replace")
            outcome.premature_eof = True
            outcome.total_seconds = time.monotonic() - started
            return outcome
        sock = connection.sock
        while True:
            now = time.monotonic()
            if now >= deadline:
                outcome.total_timeout = True
                break
            if outcome.first_byte is None:
                wait = min(max(0.05, first_byte_deadline - now),
                           max(0.05, deadline - now))
            else:
                wait = min(max(0.05, heartbeat_seconds),
                           max(0.05, deadline - now))
            if sock is not None:
                sock.settimeout(wait)
            try:
                chunk = response.read1(65536)
            except (TimeoutError, socket.timeout):
                if outcome.first_byte is None and time.monotonic() >= first_byte_deadline:
                    outcome.first_byte_timeout = True
                    break
                continue
            except (OSError, ValueError, HTTPException) as error:
                outcome.connection_error = type(error).__name__
                break
            if not chunk:
                break
            arrived = time.monotonic()
            first_chunk = outcome.first_byte is None
            if first_chunk:
                outcome.first_byte = arrived - started
                outcome.first_byte_at = arrived
                gap = 0.0
                if outcome.first_byte > first_byte_timeout:
                    outcome.first_byte_timeout = True
                    break
            else:
                gap = arrived - last_chunk
            last_chunk = arrived
            if gap > outcome.max_gap:
                outcome.max_gap = gap
            # A heartbeat is only expected when the connection would otherwise
            # look dead.  The app deliberately does not inject one in the
            # middle of an incomplete frame, so a gap while a partial frame is
            # buffered is not evidence of a missing heartbeat.  The first gap
            # is excluded: it is connection setup, and the first-byte timeout
            # already owns that fact.
            if not first_chunk and gap >= heartbeat_seconds \
                    and not pending_frame and not outcome.done:
                outcome.silent_without_heartbeat = max(
                    outcome.silent_without_heartbeat, gap)
            outcome.body_bytes += len(chunk)
            buffer += chunk
            if len(buffer) > 2 * 1024 * 1024:
                outcome.stream_error = "frame buffer exceeded 2 MiB"
                break
            while True:
                match = FRAME_SPLIT.search(buffer)
                if not match:
                    break
                frame = buffer[:match.start()]
                buffer = buffer[match.end():]
                if not frame.strip():
                    continue
                outcome.frames += 1
                kind, done, error = _classify(frame)
                if b"chatshare-keepalive" in frame:
                    outcome.heartbeats.append(arrived)
                    outcome.silent_without_heartbeat = 0.0
                if kind == "data":
                    outcome.data_frames += 1
                if done:
                    outcome.done = done
                if error:
                    outcome.stream_error = error
                if len(outcome.last_frames) >= 12:
                    outcome.last_frames.pop(0)
                outcome.last_frames.append(_short_frame(frame))
            pending_frame = bool(buffer.strip())
            if outcome.done or outcome.stream_error:
                break
        if outcome.first_byte is None and not outcome.first_byte_timeout \
                and not outcome.total_timeout and not outcome.connection_error \
                and outcome.status == 200:
            outcome.first_byte_timeout = True
        if outcome.status == 200 and not outcome.done and not outcome.stream_error:
            outcome.premature_eof = True
        if buffer.strip():
            outcome.tail = buffer[-600:].decode("utf-8", "replace")
        outcome.total_seconds = time.monotonic() - started
        return outcome
    except SessionError as error:
        outcome.connection_error = str(error)
        outcome.premature_eof = True
        outcome.total_seconds = time.monotonic() - started
        return outcome
    finally:
        if connection is not None:
            connection.close()


def _model(session: SeatSession) -> str:
    configured = os.environ.get("MIRROR_E2E_MODEL", "").strip()
    if configured:
        return configured
    # The frontend sends a concrete slug.  Discover one rather than baking a
    # name into the suite: a model rename must not look like a send failure.
    try:
        response = session.request("GET", "backend-api/models",
                                   extra={"Accept": "application/json"},
                                   timeout=10)
        if response.status == 200:
            document = json.loads(response.body.decode("utf-8", "replace"))
            models = document.get("models") if isinstance(document, dict) else None
            if isinstance(models, list):
                slugs = [item.get("slug") for item in models
                         if isinstance(item, dict) and isinstance(item.get("slug"), str)]
                if "auto" in slugs:
                    return "auto"
                if slugs:
                    return slugs[0]
    except (SessionError, ValueError, UnicodeError):
        pass
    return "auto"


def _send_body(prompt: str, model: str) -> bytes:
    """The real client's send body, measured 2026-11-20 from the browser.

    The earlier hand-written body was rejected with 422 "Invalid conversation
    body": the client sends eight more fields, and `client_prepare_state` is
    the one that says the prepare handshake already happened. A body that
    omits it is not a smaller send — it is a different, invalid request, and
    the check would have failed for the harness's reason instead of the
    product's.
    """
    message_id = str(uuid.uuid4())
    document = {
        "turn_attribution": {"turn_trigger": "composer"},
        "action": "next",
        "model": model,
        "parent_message_id": "client-created-root",
        "timezone": "America/New_York",
        "timezone_offset_min": 300,
        "is_do_not_remember": False,
        "client_contextual_info": {
            "app_name": "mirror.chatshare.tv",
            "app_surface": "codex_browser",
            "supported_beacon_actions": ["open_plan_pricing"],
            "has_web_push_capabilities": True,
            "web_push_notification_permission": "default",
        },
        "local_function_names": ["local.continue_in_work"],
        "messages": [{
            "author": {"metadata": {}, "name": None, "role": "user"},
            "channel": None,
            "content": {"content_type": "text", "parts": [prompt]},
            "create_time": time.time(),
            "end_turn": None,
            "id": message_id,
            "metadata": {"automation_creation_attribution": {
                "origin": "conversation", "flow_id": message_id}},
            "recipient": "all",
            "status": "finished_successfully",
            "update_time": None,
            "weight": 1,
        }],
        "supported_encodings": ["v1"],
        "genui_state_snapshots": [],
        "client_prepare_state": "sent",
    }
    return json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode()


def _relation(session: SeatSession) -> tuple[dict | None, str]:
    """Resolve an existing research relation, or explain why none is usable.

    A relation is (parent conversation, tool message, research session).  The
    scoped control calls are bound to those three facts; inventing them would
    test the wall, not the control plane.
    """
    conversation_id = os.environ.get("MIRROR_E2E_RESEARCH_CONVERSATION_ID", "")
    message_id = os.environ.get("MIRROR_E2E_RESEARCH_MESSAGE_ID", "")
    session_id = os.environ.get("MIRROR_E2E_RESEARCH_SESSION_ID", "")
    if conversation_id and message_id and session_id:
        return ({"conversation_id": conversation_id, "message_id": message_id,
                 "session_id": session_id}, "env")
    reports = None
    try:
        response = session.request(
            "GET", research.REPORTS + "?limit=10",
            extra={"Accept": "application/json"}, timeout=20)
        reports = response
        if response.status == 200:
            document = json.loads(response.body.decode("utf-8", "replace"))
            items = document.get("items") if isinstance(document, dict) else None
            for item in items or []:
                if not isinstance(item, dict):
                    continue
                cid = item.get("conversation_id")
                tid = item.get("tool_message_id")
                sid = item.get("session_id")
                if isinstance(cid, str) and isinstance(tid, str) and isinstance(sid, str):
                    return ({"conversation_id": cid, "message_id": tid,
                             "session_id": sid}, "reports")
    except (SessionError, ValueError, UnicodeError) as error:
        return None, f"reports unreadable: {type(error).__name__}"
    # Optional explicit conversation: derive the relation from its own tool
    # message.  This is the same metadata the server records, read back.
    if conversation_id:
        try:
            response = session.request(
                "GET", f"backend-api/conversations/{conversation_id}",
                extra={"Accept": "application/json"}, timeout=25)
            if response.status == 200:
                document = json.loads(response.body.decode("utf-8", "replace"))
                found = _walk_invocation(document)
                if found:
                    return ({**found, "conversation_id": conversation_id}, "conversation")
        except (SessionError, ValueError, UnicodeError):
            pass
    status = reports.status if reports is not None else "unavailable"
    return None, (f"no research relation (reports_status={status}); set "
                  "MIRROR_E2E_RESEARCH_CONVERSATION_ID/_MESSAGE_ID/_SESSION_ID "
                  "to test the control calls")


def _walk_invocation(value, depth: int = 0):
    """Find the tool message's research session without echoing its body."""
    if depth > 8:
        return None
    if isinstance(value, dict):
        metadata = value.get("metadata")
        if isinstance(metadata, dict):
            sdk = metadata.get("chatgpt_sdk")
            if isinstance(sdk, dict):
                response = sdk.get("tool_response_metadata")
                if isinstance(response, dict):
                    sid = response.get("async_task_conversation_id")
                    mid = value.get("id")
                    if isinstance(sid, str) and isinstance(mid, str):
                        return {"message_id": mid, "session_id": sid}
        for child in value.values():
            found = _walk_invocation(child, depth + 1)
            if found:
                return found
    elif isinstance(value, list):
        for child in value:
            found = _walk_invocation(child, depth + 1)
            if found:
                return found
    return None


def _control_body(relation: dict, name: str, arguments: dict) -> bytes:
    document = {
        "app_uri": research.APP,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
        "conversation_id": relation["conversation_id"],
        "message_id": relation["message_id"],
    }
    return json.dumps(document, separators=(",", ":")).encode()


def _research_call(session: SeatSession, relation: dict, name: str,
                   arguments: dict) -> CheckResult:
    label = f"research-{name.replace('_', '-')}"
    try:
        response = session.request(
            "POST", research.CONTROL, body=_control_body(relation, name, arguments),
            extra={"Accept": "application/json"}, timeout=30)
    except SessionError as error:
        return CheckResult("L1", label, False, evidence=f"error={error}")
    evidence = f"status={response.status}"
    if response.status == 200:
        try:
            document = json.loads(response.body.decode("utf-8", "replace"))
        except (ValueError, UnicodeError):
            document = None
        if isinstance(document, dict) and (document.get("isError") is True
                                           or document.get("error")):
            return CheckResult(
                "L1", label, False,
                evidence=evidence + f" isError=true error={document.get('error')!r}")
        return CheckResult("L1", label, True, evidence=evidence)
    detail = response.body[-300:].decode("utf-8", "replace")
    return CheckResult("L1", label, False,
                       evidence=evidence + f" detail={detail!r}")


def run(session: SeatSession) -> list[CheckResult]:
    """Run every L1 assertion and return one result per failure it prevents."""
    results: list[CheckResult] = []
    first_byte_timeout = _env_float("MIRROR_E2E_FIRST_BYTE_SECONDS", 60)
    total_timeout = _env_float("MIRROR_E2E_STREAM_SECONDS", 180)
    heartbeat_seconds = _env_float(
        "MIRROR_E2E_HEARTBEAT_SECONDS", float(STREAM_HEARTBEAT_SECONDS))
    prompt = os.environ.get("MIRROR_E2E_SEND_PROMPT",
                            "Reply with exactly one word: pong")

    # 1. Entry wall.  Without a seat, the chat host answers JSON 401. A 400 here
    # is the wrong service behind the host name; a 200 is the wall missing.
    wall = session.client.request(
        "GET", session.mirror_url("/"), headers={
            "Host": session.mirror_host,
            "Accept": "application/json",
            "Cookie": "",
        }, timeout=20)
    wall_detail = ""
    try:
        wall_detail = json.loads(wall.body.decode("utf-8", "replace")).get("detail", "")
    except (ValueError, UnicodeError, AttributeError):
        wall_detail = wall.body[:200].decode("utf-8", "replace")
    # The denied header is **not** part of the wall: it says "your seat pass
    # failed", and a request that carried no cookie says nothing about the
    # tab's seat. The anonymous SPA fetches this path with credentials omitted,
    # and marking it denied stopped the periodic activity check (the public
    # mirror fixed exactly this; task 2.1 ported it here). Asserting the header
    # would have locked the wrong behaviour in.
    # `header()` answers "" for a missing header, not None — `is None` here
    # would have failed for the right reason at the wrong time.
    wall_ok = (wall.status == 401
               and not wall.header("x-chatshare-denied")
               and wall_detail == WALL_DETAIL)
    results.append(CheckResult(
        "L1", "entry-wall", wall_ok,
        evidence=(f"host={session.mirror_host} status={wall.status} "
                  f"denied={wall.header('x-chatshare-denied') or 'none'} "
                  f"detail={wall_detail!r}")))

    # 2. The seat pass is honoured on the document.  This is also where the
    # per-document binding is read; a write without it is 409 by design.
    document = session.request("GET", "/", extra={
        "Accept": "text/html,application/xhtml+xml",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
    }, timeout=45)
    body = document.body
    # A real chat document is large, but this check is about the document
    # existing and being HTML rather than about a byte budget.  The structural
    # markers catch an empty 200 or a JSON error page without turning a
    # legitimately smaller build into a failure.
    document_ok = (document.status == 200
                   and "text/html" in document.header("content-type")
                   and len(body) > 500
                   and b"<html" in body.lower()
                   and b"<script" in body.lower())
    results.append(CheckResult(
        "L1", "entry-document", document_ok,
        evidence=(f"status={document.status} "
                  f"content_type={document.header('content-type') or 'none'} "
                  f"bytes={len(body)} binding={'present' if session.binding else 'absent'}")))

    # 3. The send.  This is the L1 form of the 16% truncated-stream failure:
    # status alone is not enough, the last frame has to be a completion frame.
    model = _model(session)
    body = _send_body(prompt, model)
    stream = read_stream(
        session, SEND_PATH, body,
        first_byte_timeout=first_byte_timeout,
        total_timeout=total_timeout,
        heartbeat_seconds=heartbeat_seconds)
    completion_ok = (stream.status == 200
                     and stream.done in _DONE_TEXT
                     and not stream.stream_error
                     and not stream.first_byte_timeout
                     and not stream.total_timeout)
    completion_evidence = f"model={model} " + (
        stream.evidence() if completion_ok else stream.failure_detail())
    if not completion_ok:
        tail = (stream.tail or "").lower()
        if stream.status in (401, 403, 422) and any(
                token in tail for token in
                ("sentinel", "chat-requirements", "proofofwork",
                 "proof of work", "verification")):
            completion_evidence += " hint=sentinel_handshake_required"
        if stream.status == 409:
            if "document_upgrade_required" in tail or "binding" in tail:
                completion_evidence += " hint=document_binding_missing"
            elif "seat_changed" in tail:
                completion_evidence += " hint=seat_changed"
    # The upstream's anti-automation check refuses a plain-HTTP send with
    # "Unusual activity has been detected". That is this harness's ceiling, not
    # a mirror defect: the browser earns the right to send by solving a proof of
    # work, and replaying a guessed version of that handshake is exactly what
    # `mirror/mirror/candy.py` refuses to carry. Recording it as FAIL would make
    # the suite red every run for a reason the product cannot fix; recording it
    # as PASS would hide a real truncation. SKIP names the gap instead.
    anti_automation = (stream.status == 403
                       and "unusual activity" in (stream.tail or "").lower())
    if anti_automation:
        results.append(CheckResult(
            "L1", "send-completion", False, evidence=completion_evidence,
            skipped=True, reason="sentinel_handshake_required"))
    else:
        results.append(CheckResult(
            "L1", "send-completion", completion_ok, evidence=completion_evidence))

    # 4. Heartbeat.  The stream above may never be silent long enough to
    # require one; that is a SKIP, not a silent pass.
    if stream.heartbeats:
        results.append(CheckResult(
            "L1", "send-heartbeat", True,
            evidence=(f"keepalives={len(stream.heartbeats)} "
                      f"interval={heartbeat_seconds:g}s "
                      f"max_gap={stream.max_gap:.1f}s")))
    elif stream.silent_without_heartbeat >= heartbeat_seconds:
        results.append(CheckResult(
            "L1", "send-heartbeat", False,
            evidence=(f"silent={stream.silent_without_heartbeat:.1f}s "
                      f"interval={heartbeat_seconds:g}s keepalives=0")))
    else:
        results.append(CheckResult(
            "L1", "send-heartbeat", False, skipped=True,
            reason="stream_never_silent",
            evidence=(f"max_gap={stream.max_gap:.1f}s "
                      f"interval={heartbeat_seconds:g}s")))

    # 5. Research control.  A relation is required; without one the scoped
    # endpoints are supposed to refuse, so inventing arguments would only test
    # the wall.  The relation is discovered, not fabricated.
    relation, why = _relation(session)
    if relation is None:
        for name in ("research-get-state", "research-subscribe"):
            results.append(CheckResult(
                "L1", name, False, skipped=True,
                reason="no_research_relation", evidence=why))
    else:
        results.append(_research_call(
            session, relation, "get_state",
            {"session_id": relation["session_id"]}))
        # `subscribe` is the call that returned 403 and stalled progress.
        # Empty arguments are the measured, relation-bound shape.
        results.append(_research_call(session, relation, "subscribe", {}))

    # 6. Policy denial.  The reason string is asserted, not just the status,
    # so a regression that changes the refusal into an opaque 500 or a 200 is
    # visible.  `share/v2/create` is denied both by the plan wall and by the
    # ownership check, with the same product-facing detail.
    try:
        denied = session.request(
            "POST", "backend-api/share/v2/create", body=b"{}",
            extra={"Accept": "application/json"}, timeout=20)
        denied_detail = ""
        try:
            denied_detail = json.loads(
                denied.body.decode("utf-8", "replace")).get("detail", "")
        except (ValueError, UnicodeError, AttributeError):
            denied_detail = denied.body[:200].decode("utf-8", "replace")
        denied_ok = (denied.status == 403
                     and denied.header("x-chatshare-denied") == "1"
                     and denied_detail == DENIED_DETAIL)
        results.append(CheckResult(
            "L1", "policy-denial", denied_ok,
            evidence=(f"status={denied.status} "
                      f"denied={denied.header('x-chatshare-denied') or 'none'} "
                      f"detail={redact(denied_detail)!r}")))
    except SessionError as error:
        results.append(CheckResult(
            "L1", "policy-denial", False, evidence=f"error={error}"))

    return results
