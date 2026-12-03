"""Contract tests for the two control-plane response shapes.

No network calls. Each test validates a representative response dict against
the declared schema, then exercises _who_of() from mirror.entry directly.
"""
from __future__ import annotations

import re
import sys
import types

import pytest


# ---------------------------------------------------------------------------
# Minimal stub so mirror.entry can be imported without curl_cffi installed.
# ---------------------------------------------------------------------------
def _stub_curl_cffi():
    pkg = types.ModuleType("curl_cffi")
    requests_mod = types.ModuleType("curl_cffi.requests")

    class _FakeSession:
        pass

    class _FakeError(Exception):
        pass

    requests_mod.AsyncSession = _FakeSession
    requests_mod.RequestsError = _FakeError
    pkg.requests = requests_mod
    sys.modules.setdefault("curl_cffi", pkg)
    sys.modules.setdefault("curl_cffi.requests", requests_mod)


_stub_curl_cffi()

import sys as _sys  # noqa: E402  (import after stub)
import os as _os  # noqa: E402

_MIRROR_ROOT = _os.path.join(_os.path.dirname(__file__), "..", "..", "mirror")
if _MIRROR_ROOT not in _sys.path:
    _sys.path.insert(0, _MIRROR_ROOT)

from mirror.entry import _who_of  # noqa: E402


# ---------------------------------------------------------------------------
# Schema validation helpers (no external library dependency beyond jsonschema).
# ---------------------------------------------------------------------------
try:
    from jsonschema import validate, ValidationError as _ValidationError
    _USE_JSONSCHEMA = True
except ImportError:
    _USE_JSONSCHEMA = False


_PATTERN_SEAT = r"^pb-[0-9]+$"
_PATTERN_BINDING = r"^b-[0-9]+$"
_PATTERN_GRANT = r"^[A-Za-z0-9_-]{1,128}$"
_PATTERN_PLAN = r"^(free|plus|pro)$"

SCHEMA_CONSUME = {
    "type": "object",
    "required": ["account_id", "seat", "binding_id", "grant_id", "ends_at", "user_id"],
    "properties": {
        "account_id": {"type": "string", "minLength": 1},
        "seat":       {"type": "string", "pattern": _PATTERN_SEAT},
        "binding_id": {"type": "string", "pattern": _PATTERN_BINDING},
        "grant_id":   {"type": "string", "pattern": _PATTERN_GRANT},
        "ends_at":    {"type": "integer"},
        "user_id":    {"type": "string"},
    },
    "additionalProperties": True,
}

SCHEMA_CREDENTIALS = {
    "type": "object",
    "required": ["account_id", "cookies", "user_agent", "seats", "plan"],
    "properties": {
        "account_id": {"type": "string", "minLength": 1},
        "cookies":    {"type": "object"},
        "user_agent": {"type": "string", "minLength": 1},
        "seats":      {"type": "integer"},
        "plan":       {"type": "string", "pattern": _PATTERN_PLAN},
    },
    "additionalProperties": True,
}


def _validate(instance, schema):
    if _USE_JSONSCHEMA:
        validate(instance=instance, schema=schema)
        return
    # Minimal hand-rolled fallback.
    for field in schema["required"]:
        assert field in instance, f"missing required field: {field!r}"
    for field, spec in schema["properties"].items():
        if field not in instance:
            continue
        v = instance[field]
        t = spec["type"]
        if t == "string":
            assert isinstance(v, str), f"{field} must be str, got {type(v)}"
            if "minLength" in spec:
                assert len(v) >= spec["minLength"], f"{field} must not be empty"
            if "pattern" in spec:
                assert re.fullmatch(spec["pattern"], v), (
                    f"{field}={v!r} does not match {spec['pattern']}"
                )
        elif t == "integer":
            assert isinstance(v, int) and not isinstance(v, bool), (
                f"{field} must be int, got {type(v)}"
            )
        elif t == "object":
            assert isinstance(v, dict), f"{field} must be dict, got {type(v)}"


# ---------------------------------------------------------------------------
# Contract A: POST /internal/entry/consume response
# ---------------------------------------------------------------------------

CONSUME_OK = {
    "account_id": "acc-abc123",
    "seat": "pb-7",
    "binding_id": "b-42",
    "grant_id": "grantABC_-x1",
    "ends_at": 1767312000,
    "user_id": "u-001",
}


def test_consume_schema_valid():
    _validate(CONSUME_OK, SCHEMA_CONSUME)


def test_consume_schema_missing_account_id():
    bad = {k: v for k, v in CONSUME_OK.items() if k != "account_id"}
    if _USE_JSONSCHEMA:
        with pytest.raises(_ValidationError):
            _validate(bad, SCHEMA_CONSUME)
    else:
        with pytest.raises(AssertionError):
            _validate(bad, SCHEMA_CONSUME)


def test_consume_schema_bad_seat_pattern():
    bad = {**CONSUME_OK, "seat": "seat-7"}
    if _USE_JSONSCHEMA:
        with pytest.raises(_ValidationError):
            _validate(bad, SCHEMA_CONSUME)
    else:
        with pytest.raises(AssertionError):
            _validate(bad, SCHEMA_CONSUME)


def test_consume_schema_bad_grant_too_long():
    bad = {**CONSUME_OK, "grant_id": "x" * 129}
    if _USE_JSONSCHEMA:
        with pytest.raises(_ValidationError):
            _validate(bad, SCHEMA_CONSUME)
    else:
        with pytest.raises(AssertionError):
            _validate(bad, SCHEMA_CONSUME)


# ---------------------------------------------------------------------------
# Contract B: POST /internal/account/credentials response
# ---------------------------------------------------------------------------

CREDENTIALS_OK = {
    "account_id": "acc-abc123",
    "cookies": {"__Secure-next-auth.session-token": "tok123"},
    "user_agent": "Mozilla/5.0 (compatible)",
    "seats": 5,
    "plan": "plus",
}


def test_credentials_schema_valid():
    _validate(CREDENTIALS_OK, SCHEMA_CREDENTIALS)


def test_credentials_schema_missing_cookies():
    bad = {k: v for k, v in CREDENTIALS_OK.items() if k != "cookies"}
    if _USE_JSONSCHEMA:
        with pytest.raises(_ValidationError):
            _validate(bad, SCHEMA_CREDENTIALS)
    else:
        with pytest.raises(AssertionError):
            _validate(bad, SCHEMA_CREDENTIALS)


def test_credentials_schema_bad_plan():
    bad = {**CREDENTIALS_OK, "plan": "enterprise"}
    if _USE_JSONSCHEMA:
        with pytest.raises(_ValidationError):
            _validate(bad, SCHEMA_CREDENTIALS)
    else:
        with pytest.raises(AssertionError):
            _validate(bad, SCHEMA_CREDENTIALS)


# ---------------------------------------------------------------------------
# _who_of() unit tests (mirror.entry)
# ---------------------------------------------------------------------------

def test_who_of_full_response_returns_pass():
    result = _who_of(CONSUME_OK)
    assert result is not None


def test_who_of_missing_seat_returns_none():
    bad = {k: v for k, v in CONSUME_OK.items() if k != "seat"}
    assert _who_of(bad) is None


def test_who_of_missing_account_id_returns_none():
    bad = {k: v for k, v in CONSUME_OK.items() if k != "account_id"}
    assert _who_of(bad) is None


def test_who_of_missing_binding_id_returns_none():
    bad = {k: v for k, v in CONSUME_OK.items() if k != "binding_id"}
    assert _who_of(bad) is None


def test_who_of_missing_grant_id_returns_none():
    bad = {k: v for k, v in CONSUME_OK.items() if k != "grant_id"}
    assert _who_of(bad) is None


def test_who_of_non_dict_returns_none():
    assert _who_of("not a dict") is None
    assert _who_of(None) is None
    assert _who_of([1, 2, 3]) is None
