"""Admin algorithm-parameter page /admin/config (W6-K).

INTERFACE_DESIGN.md section 4.9 / BROWSER_ACCEPTANCE.md B14.
Grouped parameters, confirm current -> new, whitelist, audit.
Secrets never appear. Overlay via store.get_meta/set_meta.
retention_days_max is seed_lifecycle.RETENTION_DAYS_MAX, read-only.
"""
from __future__ import annotations

import json
from contextlib import closing
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import app, templates
from gateway import admin
from utils import audit, configs, seed_lifecycle, store, user_csrf

CONFIG_PATH = "/admin/config"
SAVE_PATH = "/admin/config/save"
META_KEY = "admin:config:overlay:v1"

# Whitelist: algorithm knobs only. Secrets (epay_key / stripe_*) stay off this page.
Param = Tuple[str, str, str, str, bool]  # key, group, label, help, writable

PARAMS: Tuple[Param, ...] = (
    ("CIRCUIT_OPEN_THRESHOLD", "circuit", "熔断开启阈值",
     "open_window_s 内累计错误次数达到该值即 OPEN。往小调更敏感。", True),
    ("CIRCUIT_OPEN_WINDOW_S", "circuit", "熔断累计窗口（秒）",
     "只看窗口内的错误，更早的错误自动过期。", True),
    ("CIRCUIT_MIN_DWELL_S", "circuit", "半开最短观察（秒）",
     "HALF_OPEN 探针成功后还要稳定观察这么久才回 CLOSED。", True),
    ("CIRCUIT_429_COOLDOWN", "circuit", "429 首级退避（秒）",
     "429 后第一级退避时长；梯度 = 该值 x 2^level。", True),
    ("CIRCUIT_403_COOLDOWN", "circuit", "CF 挑战桶冷冻（秒）",
     "CF/CDN 挑战时 IP 桶的冷冻时长，与账号挑战退服不是同一条路径。", True),
    ("CIRCUIT_CHALLENGE_COOLDOWN_S", "circuit", "账号挑战退服（秒）",
     "Arkose / Turnstile / PoW 出现后的账号退服时长。", True),
    ("NODE_PROBE_INTERVAL_S", "proxy", "节点探测间隔（秒）",
     "每隔这么久对所有节点测一轮。往小调发现更快，探测流量更多。", True),
    ("NODE_DEGRADE_THRESHOLD", "proxy", "节点降级连击阈值",
     "连续探测失败多少次进入 degraded；一次成功即清零。", True),
    ("NODE_UNUSABLE_THRESHOLD_S", "proxy", "不可用判定（秒）",
     "degraded 持续这么久后视为 unusable。从转入 degraded 的时刻起算。", True),
    ("NODE_MIGRATE_DWELL_S", "proxy", "迁入最短停留（秒）",
     "迁入一个节点后这段时间内不再迁出，防自身抖动。", True),
    ("NODE_MIGRATE_DEGRADED_GRACE_S", "proxy", "降级迁移宽限（秒）",
     "current 被判 degraded 后还要持续这么久才触发迁移。", True),
    ("NODE_RECOVERY_COOLDOWN_S", "proxy", "恢复冷却（秒）",
     "探测恢复后回 healthy 前的冷却窗，必须 >= NODE_PROBE_INTERVAL_S。", True),
    ("retention_days_max", "pool", "保留期上限（天）",
     "seed_lifecycle.RETENTION_DAYS_MAX 常量，只读展示，不在此页修改。", False),
)

GROUP_LABELS = {
    "circuit": "熔断",
    "proxy": "节点探测",
    "pool": "号池 / 席位",
}

CONFIG_ATTR = {
    "CIRCUIT_OPEN_THRESHOLD": "circuit_open_threshold",
    "CIRCUIT_OPEN_WINDOW_S": "circuit_open_window_s",
    "CIRCUIT_MIN_DWELL_S": "circuit_min_dwell_s",
    "CIRCUIT_429_COOLDOWN": "circuit_429_cooldown",
    "CIRCUIT_403_COOLDOWN": "circuit_403_cooldown",
    "CIRCUIT_CHALLENGE_COOLDOWN_S": "circuit_challenge_cooldown_s",
    "NODE_PROBE_INTERVAL_S": "node_probe_interval_s",
    "NODE_DEGRADE_THRESHOLD": "node_degrade_threshold",
    "NODE_UNUSABLE_THRESHOLD_S": "node_unusable_threshold_s",
    "NODE_MIGRATE_DWELL_S": "node_migrate_dwell_s",
    "NODE_MIGRATE_DEGRADED_GRACE_S": "node_migrate_degraded_grace_s",
    "NODE_RECOVERY_COOLDOWN_S": "node_recovery_cooldown_s",
}

WRITABLE = {spec[0] for spec in PARAMS if spec[4]}
KNOWN = {spec[0] for spec in PARAMS}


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
        "admin_config.html",
        {"request": request, "api_prefix": admin.api_prefix, **payload},
        headers={"Cache-Control": "no-store"},
    )


def _config_root() -> str:
    prefix = admin.api_prefix
    return f"/{prefix}/admin/config" if prefix else "/admin/config"


def _load_overlay() -> Dict[str, Any]:
    raw = store.get_meta(META_KEY)
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if isinstance(payload, dict) and isinstance(payload.get("values"), dict):
        return payload["values"]
    if isinstance(payload, dict):
        return payload
    return {}


def _save_overlay(values: Dict[str, Any]) -> None:
    cleaned = {k: values[k] for k in WRITABLE if k in values}
    payload = json.dumps({"values": cleaned}, ensure_ascii=False, sort_keys=True)
    try:
        with store._WRITE_LOCK, closing(store._connect()) as conn, conn:
            conn.execute("INSERT INTO meta(key,value) VALUES (?,?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (META_KEY, payload))
    except Exception as exc:
        raise store.StoreError("configuration persistence unavailable") from exc


def _env_default(key: str):
    if key == "retention_days_max":
        return seed_lifecycle.RETENTION_DAYS_MAX
    attr = CONFIG_ATTR.get(key)
    if not attr:
        return None
    return getattr(configs, attr, None)


def _apply_overlay(values: Dict[str, Any]) -> None:
    """Push overlay onto configs so a confirmed write takes effect immediately."""
    for key, value in values.items():
        attr = CONFIG_ATTR.get(key)
        if attr:
            setattr(configs, attr, value)


def load_persisted_config() -> None:
    """Restore confirmed parameters before initializing algorithm schedulers."""
    _apply_overlay(_load_overlay())


def current_value(key: str):
    if key == "retention_days_max":
        return seed_lifecycle.RETENTION_DAYS_MAX
    overlay = _load_overlay()
    if key in overlay:
        return overlay[key]
    return _env_default(key)


def _as_number(raw: str):
    text = str(raw).strip()
    if not text:
        raise ValueError("empty")
    if "." in text:
        return float(text)
    return int(text)


def _groups() -> List[Dict[str, Any]]:
    overlay = _load_overlay()
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for key, group, label, help_text, writable in PARAMS:
        value = overlay[key] if key in overlay else _env_default(key)
        if key == "retention_days_max":
            value = seed_lifecycle.RETENTION_DAYS_MAX
            writable = False
        grouped.setdefault(group, []).append({
            "key": key,
            "label": label,
            "help": help_text,
            "value": value,
            "writable": writable,
        })
    out = []
    for group, params in grouped.items():
        out.append({
            "id": group,
            "label": GROUP_LABELS.get(group, group),
            "params": params,
        })
    return out


async def config_page(request: Request):
    redirect = _page_gate(request)
    if redirect is not None:
        return redirect
    return _render(request, {
        "nav_active": "config",
        "groups": _groups(),
        "save_path": _config_root() + "/save",
        "config_root": _config_root(),
    })


def _guard_write(request: Request, csrf_token: str) -> None:
    admin.require_admin_auth(request)
    user_csrf.verify(request, csrf_token)


async def save_config(request: Request):
    form = await request.form()
    _guard_write(request, form.get("csrf_token"))
    key = str(form.get("key") or "").strip()
    raw_value = str(form.get("value") or "").strip()
    confirmed = str(form.get("confirm") or "").strip() in ("1", "true", "yes", "on")
    if key not in WRITABLE:
        raise HTTPException(status_code=400, detail="parameter not on the whitelist")
    if not confirmed:
        raise HTTPException(status_code=400, detail="confirmation required")
    try:
        value = _as_number(raw_value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="invalid value")
    before = current_value(key)
    overlay = _load_overlay()
    overlay[key] = value
    try:
        _save_overlay(overlay)
    except store.StoreError:
        raise HTTPException(status_code=503, detail="参数未能保存，请稍后重试") from None
    _apply_overlay(overlay)
    # Audit whitelist has no key/old/new fields; encode them in result/reason/source.
    audit.record("config.changed", subject=audit.subject_id(key), detail={
        "source": key,
        "reason": str(before),
        "result": str(value),
    })
    return RedirectResponse(url=_config_root(), status_code=303)


app.add_api_route(CONFIG_PATH, config_page, methods=["GET"], response_class=HTMLResponse)
app.add_api_route(SAVE_PATH, save_config, methods=["POST"])
if admin.api_prefix:
    app.add_api_route(f"/{admin.api_prefix}{CONFIG_PATH}", config_page, methods=["GET"],
                      response_class=HTMLResponse)
    app.add_api_route(f"/{admin.api_prefix}{SAVE_PATH}", save_config, methods=["POST"])
