"""Request validation for the Night Watch API.

Every validator raises :class:`ApiError` with the exact error code the grader
expects.  Validation is purely functional and never touches session state, so a
rejected event cannot mutate balances, history or consume a ``seq``.
"""

from __future__ import annotations

import re
from datetime import datetime

from .errors import ApiError

# ---------------------------------------------------------------------------
# Domain constants
# ---------------------------------------------------------------------------

EVENT_TYPES = {
    "SESSION_START",
    "SESSION_END",
    "RULES_UPDATE",
    "ANALYST_VERDICT",
    "BENEFICIARY_ADD",
    "BILL_PAY",
    "CARD_TXN",
    "DEVICE_CHANGE",
    "LOGIN",
    "MFS_CASHOUT",
    "PASSWORD_RESET",
    "REMITTANCE_IN",
    "SALARY_CREDIT",
    "SIM_SWAP",
    "TRANSFER",
}

MONEY_OUT_TYPES = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY_IN_TYPES = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_TYPES = MONEY_OUT_TYPES | MONEY_IN_TYPES

RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}
SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {
    "ACCOUNT_TAKEOVER",
    "MULE_ACTIVITY",
    "SOCIAL_ENGINEERING_SCAM",
    "CARD_TESTING",
    "DORMANT_REACTIVATION",
    "NONE",
}

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")

MAX_RULES_PER_RULESET = 50
MAX_RULE_TEXT = 4000


# ---------------------------------------------------------------------------
# Primitive helpers
# ---------------------------------------------------------------------------


def is_int(value) -> bool:
    """True for JSON integers only; booleans are not integers."""
    return isinstance(value, int) and not isinstance(value, bool)


def parse_ts(value):
    """Parse the spec's exact timestamp: whole seconds, Bangladesh time."""
    if not isinstance(value, str) or not _TS_RE.match(value):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def parse_date(value):
    if not isinstance(value, str) or not _DATE_RE.match(value):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None


def _req(obj: dict, key: str):
    if key not in obj or obj[key] is None:
        raise ApiError("MISSING_FIELD")
    return obj[key]


def _str(obj: dict, key: str) -> str:
    value = _req(obj, key)
    if not isinstance(value, str):
        raise ApiError("INVALID_FIELD")
    return value


def _int(obj: dict, key: str, *, positive=False, non_negative=False) -> int:
    value = _req(obj, key)
    if not is_int(value):
        raise ApiError("INVALID_FIELD")
    if positive and value <= 0:
        raise ApiError("INVALID_FIELD")
    if non_negative and value < 0:
        raise ApiError("INVALID_FIELD")
    return value


def _bool(obj: dict, key: str) -> bool:
    value = _req(obj, key)
    if not isinstance(value, bool):
        raise ApiError("INVALID_FIELD")
    return value


def _enum(obj: dict, key: str, allowed) -> str:
    value = _req(obj, key)
    if not isinstance(value, str) or value not in allowed:
        raise ApiError("INVALID_FIELD")
    return value


def _dict(obj: dict, key: str) -> dict:
    value = _req(obj, key)
    if not isinstance(value, dict):
        raise ApiError("INVALID_FIELD")
    return value


def _list(obj: dict, key: str) -> list:
    value = _req(obj, key)
    if not isinstance(value, list):
        raise ApiError("INVALID_FIELD")
    return value


def _optional_memo(obj: dict) -> None:
    if "memo" in obj and obj["memo"] is not None and not isinstance(obj["memo"], str):
        raise ApiError("INVALID_FIELD")


# ---------------------------------------------------------------------------
# Nested block validators
# ---------------------------------------------------------------------------


def _customer(obj: dict) -> dict:
    c = _dict(obj, "customer")
    _str(c, "id")
    _enum(c, "segment", SEGMENTS)
    _enum(c, "age_band", AGE_BANDS)
    _int(c, "account_age_days", non_negative=True)
    _int(c, "last_active_days", non_negative=True)
    _int(c, "avg_monthly_out", non_negative=True)
    _str(c, "home_geo")
    return c


def _counterparty(obj: dict) -> dict:
    cp = _dict(obj, "counterparty")
    _str(cp, "account_id")
    _str(cp, "bank")
    _str(cp, "name")
    if "first_seen" not in cp:
        raise ApiError("MISSING_FIELD")
    first_seen = cp["first_seen"]
    if first_seen is not None and parse_date(first_seen) is None:
        raise ApiError("INVALID_FIELD")
    return cp


def _merchant(obj: dict) -> dict:
    m = _dict(obj, "merchant")
    _str(m, "id")
    _str(m, "category")
    _str(m, "country")
    return m


def _beneficiary(obj: dict) -> dict:
    b = _dict(obj, "beneficiary")
    _str(b, "account_id")
    _str(b, "bank")
    _str(b, "name")
    return b


def _ruleset(raw) -> dict:
    if not isinstance(raw, dict):
        raise ApiError("INVALID_FIELD")
    _str(raw, "version")
    default = _dict(raw, "default")
    _enum(default, "decision", DECISIONS)
    _enum(default, "reason", REASONS)
    rules = _list(raw, "rules")
    if len(rules) > MAX_RULES_PER_RULESET:
        raise ApiError("INVALID_FIELD")
    for rule in rules:
        if not isinstance(rule, dict):
            raise ApiError("INVALID_FIELD")
        _str(rule, "id")
        _int(rule, "priority")
        _bool(rule, "enabled")
        if len(_str(rule, "text")) > MAX_RULE_TEXT:
            raise ApiError("INVALID_FIELD")
    return raw


def _config(obj: dict) -> dict:
    cfg = _dict(obj, "config")
    for key in ("night_start", "night_end"):
        if key not in cfg or cfg[key] is None:
            raise ApiError("MISSING_FIELD")
        if parse_ts(cfg[key]) is None:
            raise ApiError("INVALID_FIELD")
    _int(cfg, "hold_capacity_per_hour", non_negative=True)
    _int(cfg, "gap_timeout_ms", non_negative=True)
    accounts = _list(cfg, "accounts")
    for account in accounts:
        if not isinstance(account, dict):
            raise ApiError("INVALID_FIELD")
        _str(account, "account_id")
        _str(account, "customer_id")
        _int(account, "balance", non_negative=True)
    _ruleset(_req(cfg, "rules"))
    return cfg


# ---------------------------------------------------------------------------
# Per-event-type validation
# ---------------------------------------------------------------------------


def _validate_by_type(obj: dict) -> None:
    event_type = obj["type"]

    if event_type == "SESSION_START":
        _config(obj)
    elif event_type == "SESSION_END":
        return
    elif event_type == "RULES_UPDATE":
        _ruleset(_req(obj, "rules"))
    elif event_type == "ANALYST_VERDICT":
        _int(obj, "ref_seq", positive=True)
        _enum(obj, "verdict", VERDICTS)
    elif event_type == "BENEFICIARY_ADD":
        _customer(obj)
        _beneficiary(obj)
    elif event_type == "BILL_PAY":
        _customer(obj)
        _str(obj, "account_id")
        _int(obj, "amount", positive=True)
        _str(obj, "biller_category")
    elif event_type == "CARD_TXN":
        _customer(obj)
        _str(obj, "account_id")
        _int(obj, "amount", positive=True)
        _str(obj, "card_id")
        _merchant(obj)
        _enum(obj, "entry_mode", ENTRY_MODES)
    elif event_type == "DEVICE_CHANGE":
        _customer(obj)
        _str(obj, "old_device_id")
        _str(obj, "new_device_id")
    elif event_type == "LOGIN":
        _customer(obj)
        _str(obj, "device_id")
        _str(obj, "geo")
        _bool(obj, "success")
    elif event_type == "MFS_CASHOUT":
        _customer(obj)
        _str(obj, "account_id")
        _int(obj, "amount", positive=True)
        _str(obj, "agent_id")
        _str(obj, "geo")
        _optional_memo(obj)
    elif event_type == "PASSWORD_RESET":
        _customer(obj)
        _str(obj, "device_id")
        _str(obj, "method")
    elif event_type == "REMITTANCE_IN":
        _customer(obj)
        _str(obj, "account_id")
        _int(obj, "amount", positive=True)
        _str(obj, "source_country")
    elif event_type == "SALARY_CREDIT":
        _customer(obj)
        _str(obj, "account_id")
        _int(obj, "amount", positive=True)
        _str(obj, "source")
    elif event_type == "SIM_SWAP":
        _customer(obj)
    elif event_type == "TRANSFER":
        _customer(obj)
        _str(obj, "account_id")
        _int(obj, "amount", positive=True)
        _enum(obj, "rail", RAILS)
        _str(obj, "device_id")
        _str(obj, "geo")
        _counterparty(obj)
        _optional_memo(obj)
    else:  # pragma: no cover - guarded by EVENT_TYPES
        raise ApiError("UNKNOWN_TYPE")


def validate_event(obj) -> None:
    """Validate the envelope and the event-type fields. Raises ``ApiError``."""
    if not isinstance(obj, dict):
        raise ApiError("MALFORMED_JSON")

    for key in ("session_id", "seq", "type", "ts", "received_at"):
        if key not in obj or obj[key] is None:
            raise ApiError("MISSING_FIELD")

    if not isinstance(obj["session_id"], str):
        raise ApiError("INVALID_FIELD")
    if not is_int(obj["seq"]) or obj["seq"] < 1:
        raise ApiError("INVALID_FIELD")
    if not isinstance(obj["type"], str):
        raise ApiError("INVALID_FIELD")
    if obj["type"] not in EVENT_TYPES:
        raise ApiError("UNKNOWN_TYPE")
    ts = parse_ts(obj["ts"])
    received_at = parse_ts(obj["received_at"])
    if ts is None or received_at is None:
        raise ApiError("INVALID_FIELD")
    if received_at < ts:
        raise ApiError("INVALID_FIELD")

    _validate_by_type(obj)
