"""Independent ChatShare commercial business service."""
import hashlib as _hashlib
from pathlib import Path as _Path

_STATIC = _Path(__file__).parent / 'static'


def asset_hash(name: str) -> str:
    """Return first 8 hex digits of SHA-256 of a static asset, or 'dev' if absent."""
    p = _STATIC / name
    return _hashlib.sha256(p.read_bytes()).hexdigest()[:8] if p.exists() else 'dev'
