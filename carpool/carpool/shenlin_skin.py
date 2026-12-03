"""方案 A「深林」skin for the public-benefit pages: template globals only, no behaviour."""
from __future__ import annotations

import hashlib
from pathlib import Path

_STATIC = Path(__file__).parent / 'static'


def _version(name: str) -> str:
    return hashlib.sha256((_STATIC / name).read_bytes()).hexdigest()[:10]


def install(templates) -> None:
    """Expose content-hash cache keys, same scheme as the public.css ?v= link."""
    templates.globals['shenlin_css_version'] = _version('shenlin-benefit.css')
    templates.globals['shenlin_tokens_version'] = _version('shenlin-tokens.css')
