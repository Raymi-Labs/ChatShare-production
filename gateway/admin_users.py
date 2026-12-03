"""Admin users HTML page /admin/users (W6-J).

INTERFACE_DESIGN.md section 4.6 / 4.0. HTML owns /admin/users;
JSON list moves to /admin/api/users. Ban stays on POST /admin/users/status.
Page gate matches admin_ops._page_gate: anonymous visitors get 302 /admin/login.
Read paths emit masked email and stable, non-secret user identifiers.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import app, templates
from gateway import admin
from utils import audit, entitlements, store, user_csrf
from utils.antiban.concurrency import anon_id
from utils.Logger import logger

USERS_PATH = "/admin/users"
GIFT_PATH = "/admin/users/gift"
UNBIND_PATH = "/admin/users/unbind"
DETAIL_PARAM = "user"
EXPIRING_SOON_DAYS = 7


def _page_gate(request: Request) -> Optional[RedirectResponse]:
    admin.require_ip_whitelist(request)
    admin.check_rate_limit(f"admin-page:{admin.get_client_key(request)}", 60, 60)
    if not admin.get_admin_secrets():
        raise HTTPException(
            status_code=503,
            detail="Admin backend disabled: ADMIN_PASSWORD is not configured.",
        )
    if not admin.is_admin_authorized(request):
        return RedirectResponse(url=admin.admin_login_path(), status_code=302)
    return None


def _render(request: Request, payload: Dict[str, Any]) -> HTMLResponse:
    return templates.TemplateResponse(
        "admin_users.html",
        {"request": request, "api_prefix": admin.api_prefix, **payload},
        headers={"Cache-Control": "no-store"},
    )


def _users_root() -> str:
    prefix = admin.api_prefix
    return f"/{prefix}/admin/users" if prefix else "/admin/users"


def _fmt_ts(ts) -> str:
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _as_int(value) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _public_user(row: Dict[str, Any], now: int) -> Dict[str, Any]:
    """Read-path export: masked email and stable IDs, never seed / token / raw email."""
    email = row.get("email") or ""
    seed = row.get("seed") or ""
    subject = audit.subject_id(email)
    masked = admin._mask_email(email)
    created_at = _as_int(row.get("created_at")) or 0
    lifecycle: Dict[str, Any] = {}
    try:
        lifecycle = admin._operator_lifecycle(email, seed)
    except store.StoreError:
        logger.error("[admin] user lifecycle unavailable")
        lifecycle = {"lifecycle_ok": False}

    active_orders: List[Dict[str, Any]] = []
    try:
        active_orders = entitlements.active_orders(email, now)
    except store.StoreError:
        active_orders = []

    nearest_expiry = None
    for order in active_orders:
        expires = _as_int(order.get("_expires") or order.get("expires_at"))
        if expires and (nearest_expiry is None or expires < nearest_expiry):
            nearest_expiry = expires
    days_left = None
    if nearest_expiry:
        days_left = max(0, (nearest_expiry - now + 86399) // 86400)
    expiring_soon = bool(days_left is not None and days_left <= EXPIRING_SOON_DAYS)

    seed_info = lifecycle.get("seed") or {}
    bound = bool(seed_info.get("bound"))
    account_anon = ""
    node_anon = ""
    if seed:
        user_row = store.get_user(seed) or {}
        account = user_row.get("current_account") or ""
        if account:
            account_anon = anon_id(account)
            try:
                from utils.routing import get_routing_config
                bindings = (get_routing_config() or {}).get("bindings") or {}
                binding = bindings.get(account) or {}
                proxy_url = binding.get("proxy_url") or ""
                if proxy_url:
                    node_anon = anon_id(proxy_url)
            except Exception:
                node_anon = ""

    return {
        "anon_id": subject,
        "user_id": row.get("user_id") or "",
        "email_masked": masked,
        "status": row.get("status") or "active",
        "created_on": _fmt_ts(created_at),
        "plan_count": len(active_orders),
        "expires_on": _fmt_ts(nearest_expiry),
        "days_left": days_left,
        "expiring_soon": expiring_soon,
        "bound": bound,
        "account_anon": account_anon,
        "node_anon": node_anon,
        "seed_status": seed_info.get("status") or "",
        "seed_frozen": bool(seed_info.get("frozen")),
        "lifecycle_ok": bool(lifecycle.get("lifecycle_ok", True)),
        "tier": (lifecycle.get("subscription") or {}).get("tier") or "",
        "_email": email,
        "_seed": seed,
    }


def _order_public(order: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "order_id": order.get("order_id") or "",
        "plan_id": order.get("tier_id") or "",
        "tier": order.get("_tier") or "",
        "status": order.get("status") or "",
        "amount": order.get("amount") or "",
        "expires_on": _fmt_ts(order.get("_expires") or order.get("expires_at")),
        "created_on": _fmt_ts(order.get("created_at")),
    }


def _usage_public(seed: str) -> Dict[str, Any]:
    if not seed:
        return {"available": True, "total": 0, "recent": []}
    try:
        total = store.query_usage_count(seed=seed, since=0)
        recent = store.query_seed_usage(seed, since=0, limit=20)
    except store.StoreError:
        return {"available": False, "reason": "usage lookup unavailable",
                "total": None, "recent": []}
    public_recent = []
    for event in recent:
        public_recent.append({
            "kind": event.get("kind") or "",
            "at": _fmt_ts(event.get("created_at")),
        })
    return {"available": True, "total": total, "recent": public_recent}


def _detail_for(public: Dict[str, Any], now: int) -> Dict[str, Any]:
    email = public["_email"]
    seed = public["_seed"]
    orders = []
    try:
        raw_orders = store.list_orders(email=email, strict=True)
    except store.StoreError:
        raw_orders = []
    for order in raw_orders:
        tagged = dict(order)
        window = None
        try:
            from utils.entitlements import _order_window
            window = _order_window(order)
        except Exception:
            window = None
        if window:
            tagged["_tier"] = window[0]
            tagged["_expires"] = window[2]
        orders.append(_order_public(tagged))
    seats = []
    if public.get("account_anon") or public.get("bound"):
        seats.append({
            "plan": public.get("tier") or "",
            "status": public.get("seed_status") or public.get("status") or "",
            "expires_on": public.get("expires_on") or "",
            "account_anon": public.get("account_anon") or "",
            "node_anon": public.get("node_anon") or "",
        })
    return {
        **{k: v for k, v in public.items() if not k.startswith("_")},
        "orders": orders,
        "seats": seats,
        "usage": _usage_public(seed),
    }


def _collect(now: Optional[int] = None) -> List[Dict[str, Any]]:
    now = int(time.time()) if now is None else int(now)
    rows = []
    for row in store.list_user_auth():
        rows.append(_public_user(row, now))
    return rows


def _find_by_subject(subject: str, rows: Optional[List[Dict[str, Any]]] = None
                     ) -> Optional[Dict[str, Any]]:
    subject = (subject or "").strip()
    if not subject:
        return None
    for row in rows if rows is not None else _collect():
        if row.get("anon_id") == subject:
            return row
    return None


def _strip_secrets(row: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in row.items() if not k.startswith("_")}


async def users_page(request: Request):
    """User admin (section 4.6): masked list and detail with stable operation links."""
    redirect = _page_gate(request)
    if redirect is not None:
        return redirect
    now = int(time.time())
    rows = _collect(now)
    wanted = (request.query_params.get(DETAIL_PARAM) or "").strip()
    detail = None
    detail_missing = False
    if wanted:
        match = _find_by_subject(wanted, rows)
        if match is None:
            detail_missing = True
        else:
            detail = _detail_for(match, now)
    public_rows = [_strip_secrets(row) for row in rows]
    return _render(request, {
        "nav_active": "users",
        "users": public_rows,
        "detail": detail,
        "detail_missing": detail_missing,
        "users_root": _users_root(),
        "entitlement_ops_path": _users_root().removesuffix("/users") + "/entitlement-ops",
        "status_path": _users_root() + "/status",
        "detail_param": DETAIL_PARAM,
    })


def _guard_write(request: Request, csrf_token: str) -> None:
    admin.require_admin_auth(request)
    user_csrf.verify(request, csrf_token)


async def _refuse_legacy_operation(request: Request, action: str):
    """Keep old bookmarked clients authenticated without mutating legacy state."""
    form = await request.form()
    _guard_write(request, form.get("csrf_token"))
    subject = str(form.get("subject") or "").strip()
    if _find_by_subject(subject) is None:
        audit.record(action, ok=False, subject=subject,
                     detail={"reason": "user_not_found", "source": "admin_html"})
        raise HTTPException(status_code=404, detail="user not found")
    audit.record(action, ok=False, subject=subject,
                 detail={"reason": "explicit_entitlement_required", "source": "admin_html"})
    root = _users_root().removesuffix("/users") + "/entitlement-ops"
    raise HTTPException(status_code=409, detail=f"请前往 {root}，选择具体权益后预览并确认操作。")


async def gift_days(request: Request):
    return await _refuse_legacy_operation(request, "user.gift_days")


async def force_unbind(request: Request):
    return await _refuse_legacy_operation(request, "user.force_unbind")


WRITE_HANDLERS: Dict[str, Callable] = {
    GIFT_PATH: gift_days,
    UNBIND_PATH: force_unbind,
}

app.add_api_route(USERS_PATH, users_page, methods=["GET"], response_class=HTMLResponse)
app.add_api_route(GIFT_PATH, gift_days, methods=["POST"])
app.add_api_route(UNBIND_PATH, force_unbind, methods=["POST"])
if admin.api_prefix:
    app.add_api_route(f"/{admin.api_prefix}{USERS_PATH}", users_page, methods=["GET"],
                      response_class=HTMLResponse)
    app.add_api_route(f"/{admin.api_prefix}{GIFT_PATH}", gift_days, methods=["POST"])
    app.add_api_route(f"/{admin.api_prefix}{UNBIND_PATH}", force_unbind, methods=["POST"])
