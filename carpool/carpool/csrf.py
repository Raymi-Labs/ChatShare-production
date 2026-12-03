"""Admin form protection independent of SameSite and sibling origins."""
import hashlib
import hmac

from fastapi import HTTPException, Request

from . import admins


def token_for(sid: str) -> str:
    return hmac.new(sid.encode(), b"carpool-admin-csrf-v1", hashlib.sha256).hexdigest() if sid else ""


async def protect(request: Request) -> None:
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    from .config import settings
    if request.headers.get("origin") != settings.public_origin:
        raise HTTPException(403, "Invalid origin")
    if request.url.path == "/admin/login":
        return
    expected = token_for(request.cookies.get(admins.COOKIE, ""))
    form = await request.form()
    supplied = request.headers.get("x-csrf-token") or str(form.get("csrf_token") or "")
    if not expected or not hmac.compare_digest(expected, supplied):
        raise HTTPException(403, "Invalid CSRF token")
