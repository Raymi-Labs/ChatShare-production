"""号池导入解析：粘贴 / 文件文本 -> 逐条凭据（INTERFACE_DESIGN.md §4.2.3 / §5.1–5.2）。

纯函数：不写库、不碰 FastAPI。预览与提交共用同一份解析结果。
"""
from __future__ import annotations

import csv
import io
import hashlib
import json
import re
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from utils.token_type import detect_token_type

CLOCK_SKEW_S = 120
MAX_JSON_DEPTH = 64
PASTE_MAX_LINES = 5000
UPLOAD_MAX_BYTES = 4 * 1024 * 1024
TEXT_EXTENSIONS = ("txt", "json", "csv", "text")

_TOKEN_KEYS = {
    "access_token", "accesstoken", "token", "session_token", "sessiontoken",
    "refresh_token", "refreshtoken", "session",
}
_EMAIL_KEYS = {"email"}
_ACCOUNT_KEYS = {"account_id", "chatgpt_account_id", "accountid"}
_USER_KEYS = {"user_id", "chatgpt_user_id", "userid"}
_PLAN_KEYS = {"plan_type", "plantype", "plan"}
_NOTE_KEYS = {"note", "remark", "comment"}

_CHUNK_RE = re.compile(r"^(?P<name>.+)\.(?P<idx>\d+)(?:[:=](?P<value>.*))?$")
_BARE_OK = re.compile(r"^[A-Za-z0-9_\-\.]+$")


def sha256_hex(value: str) -> str:
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()


def mask_secret(text: str) -> str:
    """失败清单 / 预览原文打码。脱敏档不得出现 eyJ / sess- / rt_ 明文。"""
    if not text:
        return ""
    out = re.sub(r"eyJ[A-Za-z0-9_\-\.=]+", "[redacted-jwt]", text)
    out = re.sub(r"sess-[A-Za-z0-9_\-\.]+", "[redacted-session]", out)
    out = re.sub(r"rt_[A-Za-z0-9_\-\.]+", "[redacted-refresh]", out)
    out = re.sub(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{20,}(?:\.[A-Za-z0-9_-]+)*", "[redacted-opaque]", out)
    return out


def _plain(value) -> str:
    return str(value or "").strip()


def _normalize_text(text: str) -> str:
    raw = str(text or "").replace("\ufeff", "")
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    raw = raw.replace("；", ";").replace("：", ":")
    return raw


def _looks_like_json(text: str) -> bool:
    stripped = text.lstrip()
    return stripped.startswith("{") or stripped.startswith("[")


def _decode_jwt_payload(token: str) -> dict:
    try:
        from gateway.identity import decode_jwt_payload
        return decode_jwt_payload(token) or {}
    except Exception:
        return {}


def enrich_jwt(token: str, now: Optional[float] = None) -> Tuple[Dict[str, str], List[str]]:
    """JWT 富化：补 email / 档位 / 账号 / user id；过期带 120s 时钟偏斜。

    非 JWT 只告警，不报错。过期只降级为警告，不计格式失败。
    """
    warnings: List[str] = []
    kind = detect_token_type(token)
    if kind != "AccessToken" or token.count(".") < 2:
        warnings.append("无法校验过期时间和账号身份")
        return {}, warnings
    claims = _decode_jwt_payload(token)
    if not claims:
        warnings.append("无法校验过期时间和账号身份")
        return {}, warnings
    auth = claims.get("https://api.openai.com/auth") or {}
    profile = claims.get("https://api.openai.com/profile") or {}
    if not isinstance(auth, dict):
        auth = {}
    if not isinstance(profile, dict):
        profile = {}
    info = {
        "email": _plain(claims.get("email") or profile.get("email") or ""),
        "plan_type": _plain(claims.get("plan_type") or auth.get("chatgpt_plan_type") or ""),
        "account_id": _plain(auth.get("chatgpt_account_id") or claims.get("chatgpt_account_id") or ""),
        "user_id": _plain(auth.get("chatgpt_user_id") or auth.get("user_id") or claims.get("user_id") or ""),
    }
    exp = claims.get("exp")
    try:
        exp_i = int(exp)
    except (TypeError, ValueError):
        exp_i = 0
    now = time.time() if now is None else float(now)
    if exp_i and (exp_i + CLOCK_SKEW_S) < now:
        warnings.append("JWT 已过期（已按警告导入，未计为格式失败）")
    return info, warnings


def _json_depth(obj, depth=0) -> None:
    if depth > MAX_JSON_DEPTH:
        raise ValueError("JSON 嵌套超过 64 层")
    values = obj.values() if isinstance(obj, dict) else obj if isinstance(obj, list) else ()
    for value in values:
        if isinstance(value, (dict, list)):
            _json_depth(value, depth + 1)


_CREDENTIAL_FIELDS = {
    "accesstoken": "access_token", "sessiontoken": "session_token", "session": "session_token",
    "refreshtoken": "refresh_token", "idtoken": "id_token", "clientid": "client_id",
    "expiresat": "expires_at",
}
_CREDENTIAL_KINDS = {"SessionToken": "session_token", "RefreshToken": "refresh_token",
                     "AccessToken": "access_token"}


def _credential_fields(obj: dict) -> Tuple[dict, str]:
    bundle, generic = {}, ""
    for key, value in obj.items():
        name = str(key).lower().replace("_", "").replace("-", "")
        canonical = _CREDENTIAL_FIELDS.get(name)
        if name == "token" and isinstance(value, str):
            generic = value.strip()
            continue
        if canonical is None or value is None or value == "":
            continue
        if canonical == "expires_at" and type(value) in (int, float):
            parsed = value
        elif isinstance(value, str):
            parsed = value.strip()
        else:
            raise ValueError("凭据字段类型无效")
        if canonical == "session_token" and not parsed.startswith("sess-"):
            parsed = "sess-" + parsed
        if canonical in bundle and bundle[canonical] != parsed:
            raise ValueError("同一凭据字段存在冲突值")
        bundle[canonical] = parsed
    if generic:
        kind = _CREDENTIAL_KINDS.get(detect_token_type(generic))
        if kind:
            if kind in bundle and bundle[kind] != generic:
                raise ValueError("同一凭据字段存在冲突值")
            bundle[kind] = generic
    return bundle, generic



def primary_credential(bundle: dict, fallback: str = "") -> str:
    return next((bundle[name] for name in ("session_token", "refresh_token", "access_token")
                 if isinstance(bundle.get(name), str) and bundle[name]), fallback)


def _walk(obj, depth: int, acc: List[Dict[str, Any]]) -> None:
    if isinstance(obj, list):
        for item in obj:
            _walk(item, depth + 1, acc)
    elif isinstance(obj, dict):
        extracted = _extract_from_dict(obj)
        if extracted.get("token") or extracted.get("error"):
            acc.append(extracted)
        # Credential fields are scoped to this record and its `tokens` object.
        # Do not interpret arbitrary metadata/user/account subobjects as accounts.


def _extract_from_dict(obj: dict) -> Dict[str, Any]:
    extracted = {"token": "", "email": "", "account_id": "", "user_id": "",
                 "plan_type": "", "note": ""}
    for key, value in obj.items():
        low = str(key).lower().replace("-", "")
        if not isinstance(value, str) or not value.strip():
            continue
        for names, field in ((_EMAIL_KEYS, "email"), (_ACCOUNT_KEYS, "account_id"),
                             (_USER_KEYS, "user_id"), (_PLAN_KEYS, "plan_type"), (_NOTE_KEYS, "note")):
            if low in names and not extracted[field]:
                extracted[field] = value.strip()
    user = obj.get("user") if isinstance(obj.get("user"), dict) else {}
    account = obj.get("account") if isinstance(obj.get("account"), dict) else {}
    extracted["email"] = extracted["email"] or _plain(user.get("email"))
    extracted["user_id"] = extracted["user_id"] or _plain(user.get("id"))
    extracted["account_id"] = extracted["account_id"] or _plain(account.get("id"))
    extracted["plan_type"] = extracted["plan_type"] or _plain(account.get("planType") or account.get("plan_type"))
    try:
        bundle, generic = _credential_fields(obj)
        nested = obj.get("tokens") if isinstance(obj.get("tokens"), dict) else {}
        nested_bundle, nested_generic = _credential_fields(nested)
        for key, value in nested_bundle.items():
            if key in bundle and bundle[key] != value:
                raise ValueError("同一凭据字段存在冲突值")
            bundle[key] = value
        # Recognize the observed Codex export format, not an arbitrary JWT client.
        # Claims select an OAuth client only; live qualification still proves identity
        # and Chat capability. Never turn a recognized RT into a website session.
        if obj.get("type") == "codex" and bundle.get("refresh_token"):
            claims = _decode_jwt_payload(bundle.get("access_token", ""))
            codex_client = "app_EMoamEEZ73f0CkXaXp7hrann"
            if (claims.get("iss") == "https://auth.openai.com"
                    and claims.get("client_id") == codex_client):
                if bundle.get("client_id") not in (None, codex_client):
                    raise ValueError("OAuth 客户端与 Codex 凭据声明冲突")
                bundle["client_id"] = codex_client
        extracted["credential_set"] = bundle
        extracted["token"] = primary_credential(bundle, generic or nested_generic)
    except ValueError as exc:
        extracted["error"] = str(exc)
    return extracted


def _json_stream(text: str) -> List[Any]:
    decoder = json.JSONDecoder()
    idx = 0
    n = len(text)
    objs: List[Any] = []
    while idx < n:
        while idx < n and text[idx].isspace():
            idx += 1
        if idx >= n:
            break
        try:
            obj, end = decoder.raw_decode(text, idx)
        except json.JSONDecodeError as exc:
            raise ValueError("JSON 解析失败：存在未解析内容") from exc
        objs.append(obj)
        idx = end
    return objs


def _records_from_json_text(text: str) -> List[Dict[str, Any]]:
    objs = _json_stream(text)
    records: List[Dict[str, Any]] = []
    for obj in objs:
        _json_depth(obj)
        _walk(obj, 0, records)
    return records


def _is_comment_or_blank(line: str) -> bool:
    stripped = line.strip()
    return (not stripped) or stripped.startswith("#")


def _split_physical_lines(text: str) -> List[Tuple[int, str]]:
    normalized = _normalize_text(text)
    return [(i, raw) for i, raw in enumerate(normalized.split("\n"), start=1)]


def _join_chunks(lines: Sequence[Tuple[int, str]]) -> List[Tuple[int, str, bool]]:
    """分片 cookie 的 .0 .1 .2 后缀拼回一条。返回 (lineno, text, skipped_comment)."""
    out: List[Tuple[int, str, bool]] = []
    pending_name = ""
    pending_parts: Dict[int, str] = {}
    pending_line = 0

    def flush():
        nonlocal pending_name, pending_parts, pending_line
        if not pending_name:
            return
        values = [pending_parts[i] for i in sorted(pending_parts)]
        joined = "|||".join(values)
        out.append((pending_line, joined, False))
        pending_name = ""
        pending_parts = {}
        pending_line = 0

    for lineno, raw in lines:
        if _is_comment_or_blank(raw):
            flush()
            out.append((lineno, raw, True))
            continue
        match = _CHUNK_RE.match(raw.strip())
        if match and match.group("name") and match.group("idx") is not None:
            name = match.group("name")
            idx = int(match.group("idx"))
            value = match.group("value") or ""
            if pending_name and pending_name != name:
                flush()
            if not pending_name:
                pending_name = name
                pending_line = lineno
            pending_parts[idx] = value
            continue
        flush()
        out.append((lineno, raw, False))
    flush()
    return out


def _bare_token(line: str) -> str:
    return line.strip()


def _is_plausible_token(token: str) -> bool:
    kind = detect_token_type(token)
    if kind in ("AccessToken", "SessionToken", "RefreshToken"):
        return True
    if kind == "CustomToken" and len(token) >= 20 and _BARE_OK.match(token):
        return True
    if "|||" in token and len(token) >= 8:
        return True
    return False


def parse_import_text(text: str, *, max_lines: int = PASTE_MAX_LINES,
                      limit_label: str = "粘贴内容") -> Dict[str, Any]:
    """解析一整批。只读。超限抛 ValueError（调用方转 HTTP 400）。"""
    normalized = _normalize_text(text)
    physical = _split_physical_lines(normalized)
    candidates = [(n, raw) for n, raw in physical if not _is_comment_or_blank(raw)]
    if len(candidates) > max_lines:
        raise ValueError(
            f"{limit_label} 共 {len(candidates)} 条，超过上限 {max_lines} 条；"
            "一条都没有写入（不做静默截断）。请分批导入。"
        )

    records: List[Dict[str, Any]] = []
    # CSV is a real interchange format, including quoted newlines in notes.
    first = normalized.split("\n", 1)[0].strip()
    if any(key in first.lower().replace('"', '').split(",") for key in _TOKEN_KEYS):
        for position, row in enumerate(csv.DictReader(io.StringIO(normalized)), 2):
            record = _extract_from_dict(row)
            record.update(line=position, raw=record.get("token") or "CSV 缺少凭据")
            records.append(record)
        if len(records) > max_lines:
            raise ValueError(f"展开后共 {len(records)} 条，超过上限 {max_lines} 条")
        return _itemize(records, physical)

    if normalized.strip() and _looks_like_json(normalized):
        try:
            json_records = _records_from_json_text(normalized)
            consumed = bool(_json_stream(normalized))
        except ValueError as exc:
            if "64" in str(exc):
                raise
            json_records, consumed = [], False
        if consumed and json_records:
            if len(json_records) > max_lines:
                raise ValueError(f"展开后共 {len(json_records)} 条，超过上限 {max_lines} 条")
            for rec in json_records:
                rec["line"] = 1
                rec["raw"] = rec.get("token") or ""
                records.append(rec)
            return _itemize(records, physical)
        if consumed and not json_records and "\n" not in normalized.strip():
            records.append({"token": "", "line": 1, "raw": "[JSON record]",
                            "error": "JSON 解析失败：未找到凭据字段"})
            return _itemize(records, physical)

    for lineno, raw, skipped in _join_chunks(physical):
        if skipped:
            continue
        stripped = raw.strip()
        if _looks_like_json(stripped):
            try:
                json_records = _records_from_json_text(stripped)
            except ValueError:
                json_records = []
            if json_records:
                for rec in json_records:
                    rec["line"] = lineno
                    rec["raw"] = rec.get("token") or stripped
                    records.append(rec)
                continue
            records.append({"token": "", "line": lineno, "raw": "[invalid JSON]",
                            "error": "JSON 解析失败"})
            continue
        token = _bare_token(stripped)
        records.append({"token": token, "line": lineno, "raw": stripped})
    if len(records) > max_lines:
        raise ValueError(f"展开后共 {len(records)} 条，超过上限 {max_lines} 条")
    return _itemize(records, physical)


def _itemize(records: List[Dict[str, Any]], physical: Sequence[Tuple[int, str]]) -> Dict[str, Any]:
    items: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    warnings: List[str] = []
    buckets = {"SessionToken": 0, "RefreshToken": 0, "AccessToken": 0, "无法识别": 0, "cookie": 0}
    blank = comment = 0
    for _, raw in physical:
        stripped = raw.strip()
        if not stripped:
            blank += 1
        elif stripped.startswith("#"):
            comment += 1

    for position, rec in enumerate(records, start=1):
        token = _plain(rec.get("token"))
        lineno = int(rec.get("line") or position)
        raw = rec.get("raw") or token
        if rec.get("error") or not token or not _is_plausible_token(token):
            message = rec.get("error") or "无法识别的凭据"
            buckets["无法识别"] += 1
            failure = {
                "index": position, "line": lineno, "name": "", "action": "failed",
                "account_id": "", "message": message, "raw": mask_secret(raw),
                "kind": "无法识别",
            }
            errors.append(failure)
            items.append(failure)
            continue
        kind = detect_token_type(token)
        bundle = dict(rec.get("credential_set") or {})
        if not bundle:
            credential_kind = _CREDENTIAL_KINDS.get(kind)
            if credential_kind:
                bundle[credential_kind] = token
        extra, jwt_warnings = enrich_jwt(bundle.get("access_token") or token)
        warnings.extend(jwt_warnings)
        email = _plain(rec.get("email")) or extra.get("email") or ""
        plan = _plain(rec.get("plan_type")) or extra.get("plan_type") or ""
        account_id = _plain(rec.get("account_id")) or extra.get("account_id") or ""
        user_id = _plain(rec.get("user_id")) or extra.get("user_id") or ""
        note = _plain(rec.get("note"))
        bucket_key = kind if kind in buckets else ("cookie" if kind == "CustomToken" else "无法识别")
        if bucket_key in buckets:
            buckets[bucket_key] += 1
        else:
            buckets["无法识别"] += 1
        items.append({
            "index": position,
            "line": lineno,
            "name": kind,
            "action": "created",
            "account_id": account_id,
            "message": "",
            "raw": mask_secret(raw),
            "kind": kind,
            "plan": plan or "",
            "email": email,
            "user_id": user_id,
            "note": note,
            "_token": token,
            "_email": email.lower(),
            "_account_id": account_id,
            "_user_id": user_id,
            "_plan": plan,
            "_note": note,
            "_kind": kind,
            "_credential_set": bundle,
            "_credential_input": dict(bundle),
            "_token_input": token,
            "_identity_input": {"_account_id": account_id, "_user_id": user_id},
        })
    return {
        "items": items,
        "errors": errors,
        "warnings": warnings,
        "buckets": buckets,
        "blank": blank,
        "comment": comment,
    }


def identity_keys(item: Dict[str, Any]) -> List[str]:
    """四类去重键。email 仅当 account 与 user 都空时使用。"""
    token = item.get("_token") or ""
    user_id = item.get("_user_id") or ""
    account_id = item.get("_account_id") or ""
    email = (item.get("_email") or "").lower()
    keys: List[str] = []
    if token:
        keys.append("access:" + sha256_hex(token))
    for kind in ("session_token", "refresh_token", "access_token"):
        value = (item.get("_credential_set") or {}).get(kind)
        if isinstance(value, str) and value:
            keys.append("access:" + sha256_hex(value))
    if account_id:
        keys.append("account:" + account_id)
    elif user_id:
        keys.append("user:" + user_id)
    if email and not user_id and not account_id:
        keys.append("email:" + email)
    return keys


def account_conflict(existing: Dict[str, Any], incoming: Dict[str, Any]) -> bool:
    """明确的 workspace 或 member 身份冲突均不合并。"""
    left_account = existing.get("_account_id") or existing.get("account_id") or ""
    right_account = incoming.get("_account_id") or incoming.get("account_id") or ""
    if left_account and right_account and left_account != right_account:
        return True
    left = existing.get("user_id") or existing.get("_user_id") or ""
    right = incoming.get("_user_id") or incoming.get("user_id") or ""
    return bool(left and right and left != right)
