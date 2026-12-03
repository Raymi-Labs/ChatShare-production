"""Expiring import previews; all account writes happen in one fenced transaction."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3

from . import accounts, audit
from . import slot_observability as snapshots

TTL = 15 * 60
MAPPING = {
    'ce0373ce': ('vm-plus-pool-1', 'plus-01'),
    'd42dccac': ('vm-plus-pool-1', 'plus-03'),
    'd6450452': ('vm-plus-pool-1', 'plus-04'),
    'dcf69745': ('vm-plus-pool-2', 'plus-08'),
    'ad8c5ae9': ('vm-plus-pool-3', 'plus-09'),
    'dd4588db': ('vm-plus-pool-3', 'plus-10'),
    '34089f9c': ('vm-plus-pool-3', 'plus-11'),
    '536347c6': ('vm-plus-pool-4', 'plus-12'),
    'e27a3a25': ('vm-pro-dual', 'pro-01'),
}

TERMINAL = ("committed", "cancelled", "expired")
PUBLIC = (
    "id",
    "account_id",
    "profile_id",
    "tier",
    "slot_id",
    "state",
    "created_at",
    "expires_at",
    "error",
)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def suggest(account):
    return MAPPING.get(account[:8])


def expire_on(conn, at):
    conn.execute(
        "UPDATE chrome_imports SET state='expired',bundle_json='',verified_json='',"
        "vnc_token_hash='',vnc_connected=0 WHERE expires_at<=? AND state NOT IN ('committed','cancelled','expired')",
        (at,),
    )


def get_on(conn, key, admin_id, sid, at):
    row = conn.execute("SELECT * FROM chrome_imports WHERE id=?", (key,)).fetchone()
    if (
        not row
        or row["admin_id"] != admin_id
        or not hmac.compare_digest(row["session_hash"], digest(sid))
        or row["expires_at"] <= at
        or row["state"] in ("cancelled", "expired")
    ):
        raise ValueError("import_unavailable")
    return dict(row)


def public(row):
    return {**{k: row[k] for k in PUBLIC}, "summary": json.loads(row["summary_json"]), "has_browser": bool(row["chrome_session"])}


def require_slot_on(conn, slot_id, tier, at):
    slot = snapshots.get_on(conn, slot_id, at)
    if not slot["available"] or tier not in slot["tiers"]:
        raise ValueError("slot_unavailable")
    return slot


def require_profile_on(conn, slot_id, profile_id, account_id, import_id=""):
    if conn.execute("SELECT 1 FROM accounts WHERE slot_id=? AND slot_webchat_id=? AND account_id<>?",
                    (slot_id, profile_id, account_id)).fetchone():
        raise ValueError("profile_owned")
    if conn.execute("SELECT 1 FROM chrome_imports WHERE slot_id=? AND profile_id=? AND id<>? "
                    "AND state NOT IN ('committed','cancelled','expired')",
                    (slot_id, profile_id, import_id)).fetchone():
        raise ValueError("profile_busy")


def require_preview_on(conn, row):
    require_profile_on(conn, row["slot_id"], row["profile_id"], row["account_id"], row["id"])
    if row["account_id"]:
        account = accounts.get_on(conn, row["account_id"])
        if any(account[k] != row[k] for k in ("serving_revision", "binding_revision")) or account["revision"] != row["account_revision"]:
            raise ValueError("account_changed")


def create_on(conn, admin_id, sid, account_id, tier, slot_id, confirmed, at, profile_id=""):
    expire_on(conn, at)
    if tier not in ("plus", "pro") and not (tier == "free" and profile_id):
        raise ValueError("tier_invalid")
    slot = require_slot_on(conn, slot_id, tier, at)
    target = None
    members = {m["id"] for m in slot["pool_members"]}
    profile = profile_id or (next(iter(members)) if len(members) == 1 else "")
    version = 0
    if account_id:
        target = accounts.get_on(conn, account_id)
        if target["tier"] == "free" and not (confirmed and profile_id):
            raise ValueError("mapping_confirmation_required")
        if not target["slot_id"] or not target["egress_id"]:
            mapped = suggest(account_id)
            # Prefix mapping must identify exactly one account, never two UUIDs.
            if confirmed and profile_id:
                # Explicit operator mapping still requires current slot membership,
                # exclusive profile ownership, live paid-plan proof and CAS commit.
                profile = profile_id
            elif (
                not mapped
                or not confirmed
                or slot_id != mapped[0]
                or conn.execute(
                    "SELECT COUNT(*) FROM accounts WHERE substr(account_id,1,8)=?",
                    (account_id[:8],),
                ).fetchone()[0]
                != 1
            ):
                raise ValueError("mapping_confirmation_required")
            else:
                profile = mapped[1]
        else:
            if slot_id != target["slot_id"] or (profile_id and profile_id != target["slot_webchat_id"]):
                if not confirmed or not profile_id:
                    raise ValueError("mapping_confirmation_required")
                profile = profile_id
            else:
                profile = target["slot_webchat_id"] or profile
        version = conn.execute(
            "SELECT COALESCE(MAX(version),0) FROM account_credentials WHERE account_id=?",
            (account_id,),
        ).fetchone()[0]
    if profile_id:
        if profile_id not in members or (target and profile != profile_id):
            raise ValueError("profile_owned")
        profile = profile_id
    if profile not in members:
        raise ValueError("profile_member_required")
    require_profile_on(conn, slot_id, profile, account_id)
    key = secrets.token_hex(16)
    try:
        conn.execute(
            """INSERT INTO chrome_imports(id,admin_id,session_hash,account_id,profile_id,tier,slot_id,
          account_revision,serving_revision,binding_revision,credential_version,slot_revision,created_at,expires_at)
          VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                key,
                admin_id,
                digest(sid),
                account_id,
                profile,
                tier,
                slot_id,
                target["revision"] if target else -1,
                target["serving_revision"] if target else -1,
                target["binding_revision"] if target else -1,
                version,
                slot["revision"],
                at,
                at + TTL,
            ),
        )
    except sqlite3.IntegrityError:
        raise ValueError("profile_busy") from None
    audit.record_on(conn, admin_id, "import.preview", key, "slot=" + slot_id, at)
    return public(get_on(conn, key, admin_id, sid, at))


def queue_on(conn, key, admin_id, sid, action, at, bundle=None):
    row = get_on(conn, key, admin_id, sid, at)
    allowed = {
        "open": ("selected", "failed"),
        "capture": ("browser", "failed"),
        "validate": ("selected", "browser", "failed", "verified"),
    }
    if action not in allowed or row["state"] not in allowed[action]:
        raise ValueError("import_busy")
    require_slot_on(conn, row["slot_id"], row["tier"], at)
    if action == "capture" and not row["chrome_session"]:
        raise ValueError("browser_unavailable")
    encoded = ""
    if action == "validate":
        if not isinstance(bundle, dict):
            raise ValueError("bundle_required")
        if "session_token" in bundle and not row["chrome_session"]:
            raise ValueError("browser_required_for_st")
        encoded = json.dumps(bundle)
        if len(encoded.encode()) > 200000:
            raise ValueError("bundle_too_large")
    conn.execute(
        "UPDATE chrome_imports SET state=?,bundle_json=?,verified_json='',summary_json='{}',error='',"
        "vnc_token_hash='',vnc_connected=0 WHERE id=?",
        ("opening" if action == "open" else "validating", encoded, key),
    )
    return snapshots.enqueue_on(conn, "chrome." + action, key, admin_id, at)


def issue_vnc_on(conn, key, admin_id, sid, at):
    row = get_on(conn, key, admin_id, sid, at)
    require_preview_on(conn, row)
    if row["state"] != "browser" or not row["chrome_session"] or row["vnc_connected"]:
        raise ValueError("browser_unavailable")
    token = secrets.token_urlsafe(32)
    conn.execute(
        "UPDATE chrome_imports SET vnc_token_hash=?,vnc_token_expires=?,vnc_used=0 WHERE id=?",
        (digest(token), at + 60, key),
    )
    audit.record_on(conn, admin_id, "chrome.token", key, "issued", at)
    return token


def consume_vnc_on(conn, key, admin_id, sid, token, at):
    row = get_on(conn, key, admin_id, sid, at)
    require_preview_on(conn, row)
    if (
        row["state"] != "browser"
        or row["vnc_used"]
        or row["vnc_connected"]
        or row["vnc_token_expires"] <= at
        or not token
        or not hmac.compare_digest(row["vnc_token_hash"], digest(token))
    ):
        raise ValueError("vnc_denied")
    conn.execute(
        "UPDATE chrome_imports SET vnc_used=1,vnc_connected=1,vnc_token_hash='' WHERE id=?",
        (key,),
    )
    audit.record_on(conn, admin_id, "chrome.access", key, "connected", at)
    return row


def commit_on(conn, key, admin_id, sid, confirmed, at):
    row = get_on(conn, key, admin_id, sid, at)
    return commit_verified_on(conn, row, confirmed, at)


def commit_verified_on(conn, row, confirmed, at):
    """Internal transaction helper; caller must fence admin session or worker lease."""
    key, admin_id = row["id"], row["admin_id"]
    if not confirmed or row["state"] != "verified":
        raise ValueError("verified_confirmation_required")
    require_preview_on(conn, row)
    slot = require_slot_on(conn, row["slot_id"], row["tier"], at)
    if row["profile_id"] not in {m["id"] for m in slot["pool_members"]}:
        raise ValueError("profile_member_required")
    if slot["revision"] != row["slot_revision"]:
        raise ValueError("slot_changed")
    proof = json.loads(row["verified_json"])
    if proof["validated_at"] + 300 <= at:
        raise ValueError("verification_expired")
    expires = proof.get("cookie_expires", {})
    if not set(expires) <= set(proof["jar"]):
        raise ValueError("invalid_cookie_expiry")
    for name, deadline in list(expires.items()):
        if deadline <= at:
            if name.startswith("__Secure-next-auth.session-token"):
                raise ValueError("session_dead")
            proof["jar"].pop(name)
            expires.pop(name)
    aid = proof["identity"]["account_id"]
    if row["account_id"]:
        target = accounts.get_on(conn, row["account_id"])
        latest = conn.execute(
            "SELECT COALESCE(MAX(version),0) FROM account_credentials WHERE account_id=?",
            (aid,),
        ).fetchone()[0]
        if (
            aid != row["account_id"]
            or target["revision"] != row["account_revision"]
            or target["serving_revision"] != row["serving_revision"]
            or target["binding_revision"] != row["binding_revision"]
            or latest != row["credential_version"]
        ):
            raise ValueError("account_changed")
    elif conn.execute("SELECT 1 FROM accounts WHERE account_id=?", (aid,)).fetchone():
        raise ValueError("account_exists")
    else:
        accounts.add_on(
            conn,
            aid,
            tier=row["tier"],
            purpose="free" if row["tier"] == "free" else "paid",
            at=at,
        )
    # Session refresh cookies from validation replace the captured jar, preserving
    # the review2fix checkpoint identity/version boundary for subsequent restarts.
    version = accounts.put_credentials_on(
        conn,
        aid,
        jar=proof["jar"],
        cookie_expires=expires,
        binding_revision=(row["binding_revision"] + 1 if row["account_id"] else 1),
        user_agent=proof["profile"]["user_agent"],
        originator="chatgpt.com",
        at=at,
    )
    conn.execute(
        """UPDATE accounts SET tier=?,purpose=?,slot_id=?,slot_webchat_id=?,slot_webchat=?,
        egress_id=?,client_egress_id=?,fingerprint=?,client_profile=?,client_profile_source='linux-chrome',
        upstream_email=?,upstream_plan=?,client_profile_at=?,slot_state='ready',serving_revision=serving_revision+1,
        binding_revision=binding_revision+1,revision=revision+1,updated_at=? WHERE account_id=?""",
        (
            row["tier"],
            "free" if row["tier"] == "free" else "paid",
            row["slot_id"],
            row["profile_id"],
            proof["chrome_base"],
            slot["egress_id"],
            slot["egress_id"],
            proof["profile"]["fingerprint"],
            json.dumps(proof["profile"]),
            proof["identity"]["email"],
            proof["identity"]["plan"],
            at,
            at,
            aid,
        ),
    )
    conn.execute("UPDATE slot_mapping_rows SET state='committed' WHERE account_id=? AND state='pending' "
                 "AND json_extract(new_json,'$.slot_id')=? AND json_extract(new_json,'$.slot_webchat_id')=?",
                 (aid, row['slot_id'], row['profile_id']))
    conn.execute(
        "INSERT INTO account_health(account_id,state,next_due_at) VALUES (?,'unchecked',?) "
        "ON CONFLICT(account_id) DO UPDATE SET state='unchecked',next_due_at=excluded.next_due_at",
        (aid, at),
    )
    conn.execute(
        "UPDATE chrome_imports SET state='committed',account_id=?,bundle_json='',verified_json='',"
        "vnc_token_hash='',vnc_connected=0 WHERE id=?",
        (aid, key),
    )
    audit.record_on(
        conn,
        admin_id,
        "import.commit",
        aid,
        f"v{version} slot={row['slot_id']} Linux Chrome",
        at,
    )
    if row["chrome_session"]:
        snapshots.enqueue_on(conn, "chrome.close", key, admin_id, at)
    return aid


def cancel_on(conn, key, admin_id, sid, at):
    row = get_on(conn, key, admin_id, sid, at)
    if row["state"] == "committed":
        raise ValueError("already_committed")
    conn.execute(
        "UPDATE chrome_imports SET state='cancelled',bundle_json='',verified_json='',vnc_token_hash='',vnc_connected=0 WHERE id=?",
        (key,),
    )
    if row["chrome_session"]:
        snapshots.enqueue_on(conn, "chrome.close", key, admin_id, at)
    audit.record_on(conn, admin_id, "import.cancel", key, at=at)
