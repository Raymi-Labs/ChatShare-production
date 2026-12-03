"""Admin form protection independent of SameSite and sibling origins."""
import hashlib
import hmac
from fastapi import HTTPException, Request
from . import admins


def token_for(sid: str) -> str:
    return hmac.new(sid.encode(), b"carpool-admin-csrf-v1", hashlib.sha256).hexdigest() if sid else ""
