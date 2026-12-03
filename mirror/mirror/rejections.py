"""Classify upstream refusals without logging their HTML, tokens or identifiers."""
from __future__ import annotations

SCAN_BYTES = 64 * 1024
MARKERS = {
    "unusual_activity": b"unusual activity",
    "javascript_required": b"enable javascript",
    "challenge_page": b"just a moment",
    "cloudflare_challenge": b"/cdn-cgi/challenge-platform/",
    "access_denied": b"access denied",
    "blocked": b"you have been blocked",
}


def markers(body: bytes) -> tuple[str, ...]:
    # Challenge pages can start with many KB of CSS; 4 KB misses their message.
    sample = body[:SCAN_BYTES].lower()
    return tuple(name for name, needle in MARKERS.items() if needle in sample)
