"""Built-in facts and time-windowed features (Rule Language section 2).

All windows are inclusive on both ends: an event at ``t`` counts a past event at
``p`` iff ``t - W <= p <= t``.  History contains every valid, non-duplicate
event already processed tonight, in ``seq`` order, whatever decision it got.
"""

from __future__ import annotations

from datetime import timedelta
from zoneinfo import ZoneInfo

from .models import MONEY_OUT_TYPES, parse_date

DHAKA = ZoneInfo("Asia/Dhaka")

OUT_TYPES = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})

BUILTIN_NAMES = frozenset(
    {
        "account.balance",
        "txn.hour",
        "txn.geo_is_home",
        "txn.amount_pct_of_monthly_avg",
        "counterparty.is_new",
        "counterparty.first_seen_days",
        "counterparty.confirmed_fraud",
        "counterparty.mins_since_beneficiary_add",
    }
)

COUNTERPARTY_FACTS = frozenset(
    {
        "counterparty.is_new",
        "counterparty.first_seen_days",
        "counterparty.confirmed_fraud",
        "counterparty.mins_since_beneficiary_add",
    }
)

FEATURE_NAMES = frozenset(
    {
        "f.agents_90m",
        "f.bills_20m",
        "f.card_30m",
        "f.card_cnt_5m",
        "f.card_count_10m",
        "f.card_max_120m",
        "f.card_max_30m",
        "f.card_txn_15m",
        "f.cash_count_60m",
        "f.cash_max_45m",
        "f.cashouts_10m",
        "f.cp_senders_30m",
        "f.cust_amt_60m",
        "f.dev_big_60m",
        "f.dev_fail_30m",
        "f.dev_people_60m",
        "f.devices_60m",
        "f.failed_25m",
        "f.failed_logins_20m",
        "f.failed_logins_30m",
        "f.failed_logins_45m",
        "f.failed_logins_60m",
        "f.last_memo",
        "f.last_out_memo",
        "f.last_reset_method",
        "f.mins_since_device_change",
        "f.mins_since_fail",
        "f.mins_since_login",
        "f.mins_since_out",
        "f.mins_since_reset",
        "f.mins_since_sim_swap",
        "f.new_device",
        "f.out_cnt_60m",
        "f.out_count_10m",
        "f.out_count_15m",
        "f.out_count_20m",
        "f.out_count_25m",
        "f.out_count_30m",
        "f.out_new_sum_90m",
        "f.out_sum_30m_inc",
        "f.out_sum_15m",
        "f.out_sum_30m",
        "f.out_sum_60m",
        "f.out_sum_90m",
        "f.payers_60m",
        "f.senders_15m",
        "f.senders_to_cp_60m",
        "f.small_card_10m",
        "f.tr_max_60m",
    }
)


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------


def get_path(obj, path: str):
    """Read a dotted path; missing keys and null values both return None."""
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _tv(value):
    """Type-tagged value for distinct counting (booleans differ from numbers)."""
    return (type(value).__name__, value)


def _same(a, b) -> bool:
    if a is None or b is None:
        return False
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    return type(a) is type(b) and a == b


class Ctx:
    """Everything needed to compute facts for one event."""

    __slots__ = ("event", "state", "ts", "type")

    def __init__(self, state, event: dict, ts) -> None:
        self.state = state
        self.event = event
        self.ts = ts
        self.type = event.get("type")


def _candidates(ctx: Ctx, types, key_path: str, window: int, include_current: bool):
    """Past events matching the sharing key inside the window, or None if the
    current event has no value at the key."""
    key = get_path(ctx.event, key_path)
    if key is None:
        return None
    low = ctx.ts - timedelta(minutes=window)
    result = []
    for entry in ctx.state.history:
        event = entry["event"]
        if event.get("type") not in types:
            continue
        if not _same(get_path(event, key_path), key):
            continue
        if low <= entry["ts"] <= ctx.ts:
            result.append(entry)
    if include_current and ctx.type in types:
        result.append({"event": ctx.event, "ts": ctx.ts, "type": ctx.type})
    return result


def _latest(ctx: Ctx, types, key_path: str):
    key = get_path(ctx.event, key_path)
    if key is None:
        return None
    best = None
    for entry in ctx.state.history:
        event = entry["event"]
        if event.get("type") not in types:
            continue
        if not _same(get_path(event, key_path), key):
            continue
        if best is None or entry["ts"] >= best["ts"]:
            best = entry
    return best


def _amount(event: dict):
    return get_path(event, "amount")


def _count(cands, predicate=None) -> int:
    if predicate is None:
        return len(cands)
    return sum(1 for entry in cands if predicate(entry["event"]))


def _sum(cands, predicate=None) -> int:
    total = 0
    for entry in cands:
        event = entry["event"]
        if predicate is not None and not predicate(event):
            continue
        amount = _amount(event)
        if amount is not None:
            total += amount
    return total


def _max(cands):
    best = None
    for entry in cands:
        amount = _amount(entry["event"])
        if amount is not None and (best is None or amount > best):
            best = amount
    return best


def _distinct(cands, path: str) -> int:
    values = set()
    for entry in cands:
        value = get_path(entry["event"], path)
        if value is not None:
            values.add(_tv(value))
    return len(values)


def _mins_since(ctx: Ctx, types, key_path: str):
    latest = _latest(ctx, types, key_path)
    if latest is None:
        return None
    return int((ctx.ts - latest["ts"]).total_seconds() // 60)


def _latest_field(ctx: Ctx, types, key_path: str, field: str):
    latest = _latest(ctx, types, key_path)
    if latest is None:
        return None
    return get_path(latest["event"], field)


# ---------------------------------------------------------------------------
# Built-in facts
# ---------------------------------------------------------------------------


def compute_builtin(name: str, ctx: Ctx):
    event = ctx.event
    is_money_out = ctx.type in MONEY_OUT_TYPES

    if name == "account.balance":
        if not is_money_out:
            return None
        return ctx.state.balances.get(event.get("account_id"))

    if name == "txn.hour":
        if not is_money_out:
            return None
        return ctx.ts.astimezone(DHAKA).hour

    if name == "txn.geo_is_home":
        if not is_money_out:
            return None
        geo = event.get("geo")
        home = get_path(event, "customer.home_geo")
        if geo is None or home is None:
            return None
        return geo == home

    if name == "txn.amount_pct_of_monthly_avg":
        if not is_money_out:
            return None
        amount = event.get("amount")
        avg = get_path(event, "customer.avg_monthly_out")
        if amount is None or avg is None:
            return None
        return (amount * 100) // max(1, avg)

    if name in COUNTERPARTY_FACTS:
        if ctx.type != "TRANSFER":
            return None
        counterparty = event.get("counterparty") or {}
        payee = counterparty.get("account_id")
        if name == "counterparty.is_new":
            return counterparty.get("first_seen") is None
        if name == "counterparty.first_seen_days":
            first_seen = counterparty.get("first_seen")
            if first_seen is None:
                return None
            seen_date = parse_date(first_seen)
            if seen_date is None:
                return None
            return (ctx.ts.astimezone(DHAKA).date() - seen_date).days
        if name == "counterparty.confirmed_fraud":
            return payee in ctx.state.confirmed_fraud_payees
        if name == "counterparty.mins_since_beneficiary_add":
            customer_id = get_path(event, "customer.id")
            latest = None
            for entry in ctx.state.history:
                past = entry["event"]
                if past.get("type") != "BENEFICIARY_ADD":
                    continue
                if get_path(past, "customer.id") != customer_id:
                    continue
                if get_path(past, "beneficiary.account_id") != payee:
                    continue
                if latest is None or entry["ts"] >= latest["ts"]:
                    latest = entry
            if latest is None:
                return None
            return int((ctx.ts - latest["ts"]).total_seconds() // 60)

    return None


# ---------------------------------------------------------------------------
# Features
# ---------------------------------------------------------------------------


def compute_feature(name: str, ctx: Ctx):
    # -- distinct-value features ------------------------------------------
    if name == "f.agents_90m":
        cands = _candidates(ctx, {"MFS_CASHOUT"}, "account_id", 90, True)
        return None if cands is None else _distinct(cands, "agent_id")
    if name == "f.cp_senders_30m":
        cands = _candidates(ctx, {"TRANSFER"}, "counterparty.account_id", 30, True)
        return None if cands is None else _distinct(cands, "account_id")
    if name == "f.dev_people_60m":
        cands = _candidates(ctx, {"LOGIN", "TRANSFER"}, "device_id", 60, False)
        return None if cands is None else _distinct(cands, "customer.id")
    if name == "f.devices_60m":
        cands = _candidates(ctx, {"LOGIN"}, "customer.id", 60, False)
        return None if cands is None else _distinct(cands, "device_id")
    if name == "f.payers_60m":
        cands = _candidates(ctx, {"TRANSFER"}, "counterparty.account_id", 60, False)
        return None if cands is None else _distinct(cands, "account_id")
    if name == "f.senders_15m":
        cands = _candidates(ctx, {"TRANSFER"}, "counterparty.account_id", 15, True)
        return None if cands is None else _distinct(cands, "account_id")
    if name == "f.senders_to_cp_60m":
        cands = _candidates(ctx, {"TRANSFER"}, "counterparty.account_id", 60, True)
        return None if cands is None else _distinct(cands, "account_id")

    # -- counting features ------------------------------------------------
    count_specs = {
        "f.bills_20m": ({"BILL_PAY"}, "account_id", 20, False, None),
        "f.card_30m": ({"CARD_TXN"}, "card_id", 30, False, None),
        "f.card_cnt_5m": ({"CARD_TXN"}, "card_id", 5, False, None),
        "f.card_count_10m": ({"CARD_TXN"}, "card_id", 10, False, None),
        "f.card_txn_15m": ({"CARD_TXN"}, "card_id", 15, False, None),
        "f.cash_count_60m": ({"MFS_CASHOUT"}, "customer.id", 60, False, None),
        "f.cashouts_10m": ({"MFS_CASHOUT"}, "account_id", 10, False, None),
        "f.dev_fail_30m": ({"LOGIN"}, "device_id", 30, False, _failed),
        "f.failed_25m": ({"LOGIN"}, "customer.id", 25, False, _failed),
        "f.failed_logins_20m": ({"LOGIN"}, "customer.id", 20, False, _failed),
        "f.failed_logins_30m": ({"LOGIN"}, "customer.id", 30, False, _failed),
        "f.failed_logins_45m": ({"LOGIN"}, "customer.id", 45, False, _failed),
        "f.failed_logins_60m": ({"LOGIN"}, "customer.id", 60, False, _failed),
        "f.out_cnt_60m": (OUT_TYPES, "account_id", 60, False, None),
        "f.out_count_10m": (OUT_TYPES, "account_id", 10, False, None),
        "f.out_count_15m": (OUT_TYPES, "account_id", 15, False, None),
        "f.out_count_20m": (OUT_TYPES, "account_id", 20, False, None),
        "f.out_count_25m": (OUT_TYPES, "account_id", 25, False, None),
        "f.out_count_30m": (OUT_TYPES, "account_id", 30, False, None),
        "f.dev_big_60m": ({"TRANSFER", "MFS_CASHOUT"}, "device_id", 60, False, _big),
        "f.small_card_10m": ({"CARD_TXN"}, "card_id", 10, False, _small),
    }
    if name in count_specs:
        types, key_path, window, include, predicate = count_specs[name]
        cands = _candidates(ctx, types, key_path, window, include)
        return None if cands is None else _count(cands, predicate)

    # -- sum features -----------------------------------------------------
    if name == "f.cust_amt_60m":
        cands = _candidates(ctx, {"TRANSFER", "LOGIN"}, "customer.id", 60, False)
        return None if cands is None else _sum(cands)
    if name == "f.out_new_sum_90m":
        cands = _candidates(ctx, {"TRANSFER"}, "account_id", 90, False)
        if cands is None:
            return None
        return _sum(cands, lambda ev: get_path(ev, "counterparty.first_seen") is None)
    if name == "f.out_sum_30m_inc":
        cands = _candidates(ctx, OUT_TYPES, "account_id", 30, True)
        return None if cands is None else _sum(cands)
    sum_specs = {
        "f.out_sum_15m": 15,
        "f.out_sum_30m": 30,
        "f.out_sum_60m": 60,
        "f.out_sum_90m": 90,
    }
    if name in sum_specs:
        cands = _candidates(ctx, OUT_TYPES, "account_id", sum_specs[name], False)
        return None if cands is None else _sum(cands)

    # -- maximum features -------------------------------------------------
    if name == "f.card_max_120m":
        cands = _candidates(ctx, {"CARD_TXN"}, "card_id", 120, True)
        return None if cands is None else _max(cands)
    if name == "f.card_max_30m":
        cands = _candidates(ctx, {"CARD_TXN"}, "card_id", 30, False)
        return None if cands is None else _max(cands)
    if name == "f.cash_max_45m":
        cands = _candidates(ctx, {"MFS_CASHOUT"}, "account_id", 45, False)
        return None if cands is None else _max(cands)
    if name == "f.tr_max_60m":
        cands = _candidates(ctx, {"TRANSFER"}, "account_id", 60, False)
        return None if cands is None else _max(cands)

    # -- "latest value" features -----------------------------------------
    if name == "f.last_memo":
        return _latest_field(ctx, {"TRANSFER"}, "account_id", "memo")
    if name == "f.last_out_memo":
        return _latest_field(ctx, {"TRANSFER", "MFS_CASHOUT"}, "account_id", "memo")
    if name == "f.last_reset_method":
        return _latest_field(ctx, {"PASSWORD_RESET"}, "customer.id", "method")
    if name == "f.new_device":
        return _latest_field(ctx, {"DEVICE_CHANGE"}, "customer.id", "new_device_id")

    # -- "minutes since" features ----------------------------------------
    minutes_specs = {
        "f.mins_since_device_change": ({"DEVICE_CHANGE"}, "customer.id"),
        "f.mins_since_fail": ({"LOGIN"}, "customer.id"),
        "f.mins_since_login": ({"LOGIN"}, "customer.id"),
        "f.mins_since_out": (OUT_TYPES, "account_id"),
        "f.mins_since_reset": ({"PASSWORD_RESET"}, "customer.id"),
        "f.mins_since_sim_swap": ({"SIM_SWAP"}, "customer.id"),
    }
    if name in minutes_specs:
        types, key_path = minutes_specs[name]
        if name == "f.mins_since_fail":
            latest = _latest_filtered(ctx, {"LOGIN"}, "customer.id", _failed)
            if latest is None:
                return None
            return int((ctx.ts - latest["ts"]).total_seconds() // 60)
        if name == "f.mins_since_login":
            latest = _latest_filtered(ctx, {"LOGIN"}, "customer.id", _succeeded)
            if latest is None:
                return None
            return int((ctx.ts - latest["ts"]).total_seconds() // 60)
        return _mins_since(ctx, types, key_path)

    return None


def _failed(event: dict) -> bool:
    return event.get("success") is False


def _succeeded(event: dict) -> bool:
    return event.get("success") is True


def _big(event: dict) -> bool:
    amount = _amount(event)
    return amount is not None and amount >= 10000


def _small(event: dict) -> bool:
    amount = _amount(event)
    return amount is not None and amount <= 100


def _latest_filtered(ctx: Ctx, types, key_path: str, predicate):
    key = get_path(ctx.event, key_path)
    if key is None:
        return None
    best = None
    for entry in ctx.state.history:
        event = entry["event"]
        if event.get("type") not in types:
            continue
        if not _same(get_path(event, key_path), key):
            continue
        if not predicate(event):
            continue
        if best is None or entry["ts"] >= best["ts"]:
            best = entry
    return best


# ---------------------------------------------------------------------------
# Dispatch used by the evaluator and by the facts output
# ---------------------------------------------------------------------------


def fact_value(name: str, ctx: Ctx):
    """Resolve any keyword leaf value; unknown keywords are missing (None)."""
    if name.startswith("event."):
        return get_path(ctx.event, name[len("event."):])
    if name in BUILTIN_NAMES:
        return compute_builtin(name, ctx)
    if name in FEATURE_NAMES:
        return compute_feature(name, ctx)
    return None
