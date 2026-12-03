"""Verified upstream memory controls and the mirror's settings write boundary."""
import json
from urllib.parse import parse_qsl

from fastapi import HTTPException

MEMORY_FEATURES = frozenset({
    "sunshine", "moonshine", "m3m", "hive_referenced_in_internal_knowledge",
})
MEMORY_PROOF_SECONDS = 30 * 60


def _settings(response):
    if response.status_code != 200:
        raise ValueError("settings_unavailable")
    headers = {str(k).lower(): str(v).lower() for k, v in response.headers.items()}
    if "json" not in headers.get("content-type", ""):
        raise ValueError("settings_unrecognized")
    body = response.json()
    settings = body.get("settings") if isinstance(body, dict) else None
    if not isinstance(settings, dict):
        raise ValueError("settings_unrecognized")
    return settings


async def prepare_memory_policy(transport, base_url, headers, impersonate):
    """Read, disable proven controls, then independently read back. Never delete."""
    headers = {**headers, "Cache-Control": "no-cache, no-store", "Pragma": "no-cache"}
    endpoint = f"{base_url.rstrip('/')}/backend-api/settings"
    try:
        initial = _settings(await transport.get(
            impersonate, f"{endpoint}/user", headers=headers, timeout=15))
        modern = "m3m" in initial or "m3m_opted_out" in initial
        required = ["m3m"] if modern else ["sunshine", "moonshine"]
        if "hive_referenced_in_internal_knowledge" in initial:
            required.append("hive_referenced_in_internal_knowledge")
        if any(type(initial.get(key)) is not bool for key in required):
            return {"status": "unknown", "reason": "settings_unrecognized"}
        for feature in required:
            # Modern immutable legacy fields cannot prove the unified control.
            if initial[feature] or feature == "m3m":
                response = await transport.patch(
                    impersonate,
                    f"{endpoint}/account_user_setting?feature={feature}&value=false",
                    headers=headers, timeout=15)
                if response.status_code != 200:
                    return {"status": "failed", "reason": "setting_write_rejected"}
        final = _settings(await transport.get(
            impersonate, f"{endpoint}/user", headers=headers, timeout=15))
        if any(final.get(key) is not False for key in required):
            return {"status": "failed", "reason": "setting_not_verified_off"}
        # A newly surfaced modern control or recording toggle needs preparation.
        if any(key in final and key not in initial for key in MEMORY_FEATURES | {"m3m_opted_out"}):
            return {"status": "unknown", "reason": "settings_changed"}
        return {"status": "ok", "reason": "ok", "adapter": "modern" if modern else "legacy",
                "settings": {key: final[key] for key in MEMORY_FEATURES if key in final}}
    except Exception:
        # Upstream text and exceptions may contain credentials or personal data.
        return {"status": "unknown", "reason": "settings_unavailable"}


async def enforce_memory_settings(request, normalized_path):
    if normalized_path.rstrip("/") != "backend-api/settings/account_user_setting":
        return
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    pairs = list(request.query_params.multi_items())
    body = await request.body()
    if body:
        content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
        if content_type == "application/x-www-form-urlencoded":
            pairs.extend(parse_qsl(body.decode("utf-8", errors="replace"), keep_blank_values=True))
        elif content_type == "application/json":
            try:
                data = json.loads(body, object_pairs_hook=lambda items: items)
            except (ValueError, UnicodeDecodeError):
                raise HTTPException(403, "Memory settings are managed by the service") from None
            if not isinstance(data, list) or any(not isinstance(item, tuple) for item in data):
                raise HTTPException(403, "Memory settings are managed by the service")
            if any(key not in {"feature", "value"} for key, _ in data):
                raise HTTPException(403, "Memory settings are managed by the service")
            pairs.extend(data)
        else:
            raise HTTPException(403, "Memory settings are managed by the service")
    features = [value for key, value in pairs if key == "feature"]
    values = [value for key, value in pairs if key == "value"]
    # Reject ambiguous forms; no upstream-dependent first/last-duplicate behavior.
    if (len(features) != 1 or len(values) != 1 or not isinstance(features[0], str)
            or any(key in MEMORY_FEATURES for key, _ in pairs)
            or (features[0] in MEMORY_FEATURES and not (values[0] is False or values[0] == "false"))):
        raise HTTPException(403, "Memory settings are managed by the service")
