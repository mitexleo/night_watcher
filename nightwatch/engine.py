"""AST evaluation, the 7-step money pipeline and analyst verdicts."""

from __future__ import annotations

import unicodedata

from .features import BUILTIN_NAMES, DHAKA, FEATURE_NAMES, Ctx, fact_value, get_path

_DECISION_RANK = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


def ack() -> dict:
    return {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


# ---------------------------------------------------------------------------
# Strict AST evaluator
# ---------------------------------------------------------------------------


def _json_type(value: str) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if value is None:
        return "null"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "other"


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _equals(fact, value) -> bool:
    if _json_type(fact) != _json_type(value):
        return False
    return fact == value


def _compare(fact, operator: str, value) -> bool:
    if operator == "is_missing":
        return fact is None
    if fact is None:
        return False

    if operator in ("eq", "neq"):
        if _json_type(fact) != _json_type(value):
            return False
        return fact == value if operator == "eq" else fact != value

    if operator in ("gt", "gte", "lt", "lte"):
        if not _is_number(fact) or not _is_number(value):
            return False
        if operator == "gt":
            return fact > value
        if operator == "gte":
            return fact >= value
        if operator == "lt":
            return fact < value
        return fact <= value

    if operator in ("in", "not_in"):
        if not isinstance(value, list):
            return False
        member = any(_equals(fact, element) for element in value)
        return member if operator == "in" else not member

    if operator == "contains_any":
        if not isinstance(fact, str) or not isinstance(value, list):
            return False
        haystack = unicodedata.normalize("NFC", fact).lower()
        for element in value:
            if not isinstance(element, str):
                continue
            if unicodedata.normalize("NFC", element).lower() in haystack:
                return True
        return False

    return False


def evaluate(node, ctx: Ctx) -> bool:
    if not isinstance(node, dict):
        return False
    if "all" in node:
        children = node["all"]
        return isinstance(children, list) and all(evaluate(child, ctx) for child in children)
    if "any" in node:
        children = node["any"]
        return isinstance(children, list) and any(evaluate(child, ctx) for child in children)
    if "not" in node:
        return not evaluate(node["not"], ctx)

    fact = node.get("fact")
    operator = node.get("op")
    if not isinstance(fact, str) or not isinstance(operator, str):
        return False
    return _compare(fact_value(fact, ctx), operator, node.get("value"))


# ---------------------------------------------------------------------------
# Facts output
# ---------------------------------------------------------------------------


def collect_referenced(rules) -> list[str]:
    """Every fact keyword referenced by the live (enabled) rules, first seen first."""
    order: dict[str, None] = {}

    def walk(node) -> None:
        if not isinstance(node, dict):
            return
        if "all" in node:
            for child in node["all"]:
                walk(child)
            return
        if "any" in node:
            for child in node["any"]:
                walk(child)
            return
        if "not" in node:
            walk(node["not"])
            return
        fact = node.get("fact")
        if isinstance(fact, str) and fact not in order:
            order[fact] = None

    for rule in rules:
        walk(rule.get("when"))
    return list(order)


def _format_value(value) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return "null"
    return str(value)


def render_facts(facts: dict) -> str:
    return ", ".join(f"{name}={_format_value(value)}" for name, value in facts.items())


def _explain(decision: str, matched: list[str], reasons: list[str], facts: dict) -> str:
    if matched:
        head = f"{decision} by {', '.join(matched)} ({', '.join(reasons)})"
    else:
        head = f"{decision} by default ({', '.join(reasons)})"
    return f"{head}; facts: {render_facts(facts)}."


# ---------------------------------------------------------------------------
# Pipeline steps
# ---------------------------------------------------------------------------


def _hour_key(ts) -> str:
    local = ts.astimezone(DHAKA)
    return f"{local.year:04d}-{local.month:02d}-{local.day:02d}T{local.hour:02d}"


def process_money_in(state, event: dict, ts, seq: int):
    account = event["account_id"]
    amount = event["amount"]
    state.balances[account] = state.balances.get(account, 0) + amount
    return 200, {
        "decision": "APPROVE",
        "reason_codes": ["NONE"],
        "matched_rules": [],
        "actions": [],
        "balance_after": state.balances[account],
        "facts": {},
        "explanation": f"APPROVE money in; credited {amount}.",
    }


def decline_system(state, event: dict, code: str):
    account = event["account_id"]
    return 200, {
        "decision": "DECLINE",
        "reason_codes": [code],
        "matched_rules": [],
        "actions": [],
        "balance_after": state.balances.get(account, 0),
        "facts": {},
        "explanation": f"DECLINE ({code}).",
    }


def process_money_out(state, event: dict, ts, seq: int):
    ctx = Ctx(state, event, ts)
    account = event["account_id"]
    amount = event["amount"]

    referenced = collect_referenced(state.rules)

    # Step 4: evaluate rules in (priority, id) order.
    matched: list[str] = []
    outcomes: list[tuple[str, str]] = []
    freeze_matched = False
    for rule in state.rules:
        if not evaluate(rule["when"], ctx):
            continue
        then = rule.get("then", {})
        matched.append(rule["id"])
        outcomes.append((then.get("decision"), then.get("reason", "NONE")))
        if then.get("decision") == "DECLINE" and then.get("freeze"):
            freeze_matched = True
        if rule.get("stop"):
            break

    if outcomes:
        decision = outcomes[0][0]
        for rule_decision, _reason in outcomes[1:]:
            if _DECISION_RANK[rule_decision] > _DECISION_RANK[decision]:
                decision = rule_decision
        reasons = [reason for rule_decision, reason in outcomes if rule_decision == decision]
    else:
        decision = state.default.get("decision", "APPROVE")
        reasons = [state.default.get("reason", "NONE")]

    # Facts are captured before any money effect (e.g. account.balance).
    facts: dict = {}
    for name in referenced:
        if name.startswith("event."):
            continue
        if name in BUILTIN_NAMES or name in FEATURE_NAMES:
            facts[name] = fact_value(name, ctx)

    # Step 5: hold capacity.
    if decision == "HOLD":
        hour_key = _hour_key(ts)
        capacity = state.config.get("hold_capacity_per_hour", 0)
        used = state.hold_counts.get(hour_key, 0)
        if used >= capacity:
            decision = "APPROVE"
            reasons = ["HOLD_CAPACITY_EXCEEDED"]
        else:
            state.hold_counts[hour_key] = used + 1

    # Step 6: freeze on a final DECLINE from a matched DECLINE rule.
    actions = []
    if decision == "DECLINE" and freeze_matched:
        state.frozen.add(account)
        actions = [{"type": "FREEZE", "account_id": account}]

    # Step 7: apply the money effect.
    internal = event.get("type") == "TRANSFER" and event.get("rail") == "INTERNAL"
    receiver = event.get("counterparty", {}).get("account_id") if internal else None
    if decision == "APPROVE":
        state.balances[account] = state.balances.get(account, 0) - amount
        if receiver is not None:
            state.balances[receiver] = state.balances.get(receiver, 0) + amount
    elif decision == "HOLD":
        state.balances[account] = state.balances.get(account, 0) - amount
        state.holds[seq] = {
            "account_id": account,
            "amount": amount,
            "open": True,
            "internal": internal,
            "receiver": receiver,
        }

    balance_after = state.balances.get(account, 0)
    return 200, {
        "decision": decision,
        "reason_codes": reasons,
        "matched_rules": matched,
        "actions": actions,
        "balance_after": balance_after,
        "facts": facts,
        "explanation": _explain(decision, matched, reasons, facts),
    }


# ---------------------------------------------------------------------------
# Analyst verdicts
# ---------------------------------------------------------------------------


def apply_verdict(state, event: dict, ts, seq: int) -> None:
    ref_seq = event["ref_seq"]
    verdict = event["verdict"]
    processed = state.processed.get(ref_seq)
    if processed is None:
        return

    # A FRAUD verdict on a transfer condemns its payee, whatever we decided.
    if verdict == "FRAUD" and processed["type"] == "TRANSFER":
        payee = get_path(processed["event"], "counterparty.account_id")
        if payee is not None:
            state.confirmed_fraud_payees.add(payee)

    hold = state.holds.get(ref_seq)
    if hold is None or not hold.get("open"):
        return

    if verdict == "FRAUD":
        state.balances[hold["account_id"]] = (
            state.balances.get(hold["account_id"], 0) + hold["amount"]
        )
    elif (
        verdict == "LEGIT"
        and hold.get("internal")
        and hold.get("receiver") is not None
    ):
        state.balances[hold["receiver"]] = (
            state.balances.get(hold["receiver"], 0) + hold["amount"]
        )
    hold["open"] = False
