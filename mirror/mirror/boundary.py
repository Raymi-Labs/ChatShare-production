"""Fail-closed request paths and SSE envelopes at the browser boundary."""
import json
import re
from functools import wraps
from urllib.parse import unquote

from fastapi.responses import JSONResponse, Response
from starlette.requests import ClientDisconnect

from . import observability as obs
from .isolate import UnsafeList


def canonical_path(path: str, raw_path: bytes | None = None) -> str:
    """Accept one unambiguous ASGI path; never repair a path after authorization."""
    raw = raw_path.decode("ascii", "strict") if raw_path is not None else path
    if re.search(r"%(?:2f|5c|25)", raw, re.I):
        raise ValueError("encoded separator")
    decoded = unquote(raw, errors="strict")
    if raw_path is not None and decoded.lstrip("/") != path:
        raise ValueError("path mismatch")
    if any(c in decoded for c in "\\?#\x00") or any(ord(c) < 32 for c in decoded):
        raise ValueError("invalid path")
    if "//" in decoded or any(p in {".", ".."} for p in decoded.split("/")):
        raise ValueError("ambiguous path")
    # Re-encoding is done once by the transport; encoded dots cannot survive here.
    if "%" in path or any(p in {".", ".."} for p in path.split("/")):
        raise ValueError("ambiguous path")
    return path


def checked_path(forward):
    @wraps(forward)
    async def call(request, path, *args, **kwargs):
        try:
            path = canonical_path(path, request.scope.get("raw_path"))
        except (ValueError, UnicodeError):
            return JSONResponse({"error": "invalid_path"}, status_code=400)
        try:
            return await forward(request, path, *args, **kwargs)
        except ClientDisconnect:
            obs.decision('request', 'client_disconnected', 499)
            return Response(status_code=499)
        except UnsafeList:
            return JSONResponse({"error": "unsafe_upstream_response"}, status_code=502,
                                headers={"cache-control": "no-store"})
    return call


def screen_event(frame: bytes, screener) -> bytes:
    """Decode SSE data lines before JSON screening, then encode one safe event."""
    data, metadata = [], []
    for line in frame.decode("utf-8", "strict").splitlines():
        if not line or line.startswith(":"):
            continue
        key, sep, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if key == "data":
            data.append(value)
        elif key in {"event", "id", "retry"}:
            metadata.append(f"{key}: {screener.scrub(value)}")
    if data:
        payload = "\n".join(data)
        if payload != "[DONE]":
            # Unknown/non-JSON payloads cannot bypass structured field screening.
            parsed = json.loads(payload)
            payload = screener.scrub(json.dumps(parsed, ensure_ascii=False))
        metadata.extend("data: " + line for line in payload.split("\n"))
    return ("\n".join(metadata) + "\n\n").encode()
