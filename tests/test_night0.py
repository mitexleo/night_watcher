"""End-to-end and edge-case tests for Night Watch.

Replays the practice night and then exercises idempotency, out-of-order
buffering, validation, hold capacity, analyst verdicts and concurrency.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sys
import time

import pytest
from httpx import ASGITransport, AsyncClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nightwatch import compiler
from nightwatch.main import app

NIGHT0_PATH = pathlib.Path(
    os.environ.get("NIGHT0_PATH", ROOT / "problem_set" / "Night_Watch_Night_0.json")
)

ATO02_WHEN = {
    "all": [
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
        {"fact": "counterparty.is_new", "op": "eq", "value": True},
        {
            "any": [
                {"fact": "event.amount", "op": "gte", "value": 50000},
                {"fact": "f.out_count_10m", "op": "gte", "value": 1},
            ]
        },
    ]
}

ATO03_WHEN = {
    "all": [
        {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
    ]
}

STUB: dict[str, dict] = {}


async def fake_llm(text: str) -> dict:
    if text in STUB:
        return STUB[text]
    lowered = text.lower()
    if "failed to log in 2 or more times in the 45 minutes" in lowered:
        return {
            "when": ATO03_WHEN,
            "decision": "HOLD",
            "reason": "ACCOUNT_TAKEOVER",
            "freeze": False,
            "stop": False,
        }
    if "sim" in lowered:
        return {
            "when": ATO02_WHEN,
            "decision": "DECLINE",
            "reason": "ACCOUNT_TAKEOVER",
            "freeze": True,
            "stop": True,
        }
    raise RuntimeError("no stub for rule text: " + text)


@pytest.fixture(autouse=True)
def _stub_llm(monkeypatch):
    monkeypatch.setattr(compiler, "_llm_compile_one", fake_llm)
    compiler._CACHE.clear()
    app.state.sessions.clear()
    STUB.clear()
    yield


def make_client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


# ---------------------------------------------------------------------------
# Event builders
# ---------------------------------------------------------------------------

CUSTOMER = {
    "id": "C-1",
    "segment": "SALARIED",
    "age_band": "26-35",
    "account_age_days": 1000,
    "last_active_days": 1,
    "avg_monthly_out": 30000,
    "home_geo": "Dhaka",
}


def config(accounts, rules=None, default=None, hold_capacity=5, gap=1500):
    return {
        "night_start": "2026-12-10T22:30:00+06:00",
        "night_end": "2026-12-11T04:00:00+06:00",
        "hold_capacity_per_hour": hold_capacity,
        "gap_timeout_ms": gap,
        "accounts": accounts,
        "rules": {
            "version": "R-T",
            "default": default or {"decision": "APPROVE", "reason": "NONE"},
            "rules": rules or [],
        },
    }


def start_event(session_id, accounts, rules=None, default=None, hold_capacity=5, gap=1500):
    ts = "2026-12-10T22:30:00+06:00"
    return {
        "session_id": session_id,
        "seq": 1,
        "type": "SESSION_START",
        "ts": ts,
        "received_at": ts,
        "config": config(accounts, rules, default, hold_capacity, gap),
    }


def transfer(
    session_id,
    seq,
    ts,
    amount,
    account="A-1",
    rail="NPSB",
    counterparty="X-1",
    customer=None,
    geo="Dhaka",
    device="D-1",
):
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "TRANSFER",
        "ts": ts,
        "received_at": ts,
        "customer": customer or dict(CUSTOMER),
        "account_id": account,
        "amount": amount,
        "rail": rail,
        "device_id": device,
        "geo": geo,
        "counterparty": {
            "account_id": counterparty,
            "bank": "Eastern Bank",
            "name": "Rakib Traders",
            "first_seen": None,
        },
    }


def login(session_id, seq, ts, success=False, customer=None):
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "LOGIN",
        "ts": ts,
        "received_at": ts,
        "customer": customer or dict(CUSTOMER),
        "device_id": "D-1",
        "geo": "Dhaka",
        "success": success,
    }


def verdict(session_id, seq, ts, ref_seq, value):
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "ANALYST_VERDICT",
        "ts": ts,
        "received_at": ts,
        "ref_seq": ref_seq,
        "verdict": value,
    }


def rules_update(session_id, seq, ts, rules, default=None):
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "RULES_UPDATE",
        "ts": ts,
        "received_at": ts,
        "rules": {
            "version": "R-U",
            "default": default or {"decision": "APPROVE", "reason": "NONE"},
            "rules": rules,
        },
    }


def hold_rule(rule_id="R-HOLD", priority=10, text="Hold it for the analysts as an account takeover and keep checking the rest."):
    STUB[text] = {
        "when": {"all": []},
        "decision": "HOLD",
        "reason": "ACCOUNT_TAKEOVER",
        "freeze": False,
        "stop": False,
    }
    return {"id": rule_id, "priority": priority, "enabled": True, "text": text}


# ---------------------------------------------------------------------------
# Night 0 replay
# ---------------------------------------------------------------------------


def _assert_delivery(delivery, response):
    expected = delivery["body"]
    assert response.status_code == delivery["status"], (
        delivery["event"]["seq"],
        response.status_code,
        response.text,
    )
    got = response.json()
    for key in ("decision", "reason_codes", "matched_rules", "actions"):
        assert got.get(key) == expected.get(key), (delivery["event"]["seq"], key, got, expected)
    if "balance_after" in expected:
        assert got.get("balance_after") == expected["balance_after"], (
            delivery["event"]["seq"],
            "balance_after",
            got,
            expected,
        )
    if "facts" in expected:
        assert got.get("facts") == expected["facts"], (
            delivery["event"]["seq"],
            "facts",
            got,
            expected,
        )


def test_night0_replay():
    if not NIGHT0_PATH.exists():
        pytest.skip(f"practice night not found at {NIGHT0_PATH}")
    night = json.loads(NIGHT0_PATH.read_text())

    async def run():
        async with make_client() as client:
            deliveries = night["deliveries"]
            i = 0
            while i < len(deliveries):
                delivery = deliveries[i]
                if delivery.get("wave") == "ooo":
                    block = delivery.get("block")
                    group = []
                    j = i
                    while (
                        j < len(deliveries)
                        and deliveries[j].get("wave") == "ooo"
                        and deliveries[j].get("block") == block
                    ):
                        group.append(deliveries[j])
                        j += 1

                    async def send(item):
                        return item, await client.post("/decide", json=item["event"])

                    # Highest seq first: exercises the gap buffer.
                    ordered = sorted(group, key=lambda item: -item["event"]["seq"])
                    for item, response in await asyncio.gather(*(send(g) for g in ordered)):
                        _assert_delivery(item, response)
                    i = j
                else:
                    response = await client.post("/decide", json=delivery["event"])
                    _assert_delivery(delivery, response)
                    i += 1

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


def test_duplicate_and_payload_mismatch():
    async def run():
        async with make_client() as client:
            await client.post("/decide", json=start_event("DUP", [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000}]))
            event = transfer("DUP", 2, "2026-12-10T23:00:00+06:00", 1000)
            first = await client.post("/decide", json=event)
            assert first.status_code == 200
            first_body = first.json()
            assert first_body["decision"] == "APPROVE"

            await client.post(
                "/decide",
                json=rules_update("DUP", 3, "2026-12-10T23:05:00+06:00", []),
            )

            replay = await client.post("/decide", json=event)
            assert replay.status_code == 200
            assert replay.json() == first_body

            changed_received_at = dict(event)
            changed_received_at["received_at"] = "2026-12-10T23:00:05+06:00"
            replay_with_delay = await client.post("/decide", json=changed_received_at)
            assert replay_with_delay.status_code == 200
            assert replay_with_delay.json() == first_body

            mismatched = dict(event)
            mismatched["amount"] = 999
            mismatch = await client.post("/decide", json=mismatched)
            assert mismatch.status_code == 409
            assert mismatch.json() == {"error": "PAYLOAD_MISMATCH"}

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Out-of-order buffering
# ---------------------------------------------------------------------------


def test_dropped_seq_times_out_then_stale():
    async def run():
        async with make_client() as client:
            await client.post(
                "/decide",
                json=start_event(
                    "DROP",
                    [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000}],
                    gap=250,
                ),
            )
            assert (await client.post("/decide", json=login("DROP", 2, "2026-12-10T23:00:00+06:00"))).status_code == 200

            began = time.monotonic()
            ahead = await client.post("/decide", json=login("DROP", 4, "2026-12-10T23:02:00+06:00"))
            elapsed = time.monotonic() - began
            assert ahead.status_code == 200
            assert elapsed >= 0.2

            late = await client.post("/decide", json=login("DROP", 3, "2026-12-10T23:01:00+06:00"))
            assert late.status_code == 409
            assert late.json() == {"error": "STALE_SEQ"}

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Validation leaves state untouched
# ---------------------------------------------------------------------------


def test_validation_errors_do_not_mutate_or_consume_seq():
    async def run():
        async with make_client() as client:
            await client.post(
                "/decide",
                json=start_event("VAL", [{"account_id": "A-1", "customer_id": "C-1", "balance": 1000}]),
            )

            missing = transfer("VAL", 2, "2026-12-10T23:00:00+06:00", 400)
            del missing["amount"]
            assert (await client.post("/decide", json=missing)).json() == {"error": "MISSING_FIELD"}

            valid = await client.post("/decide", json=transfer("VAL", 2, "2026-12-10T23:00:00+06:00", 400))
            assert valid.status_code == 200
            assert valid.json()["balance_after"] == 600

            negative = transfer("VAL", 3, "2026-12-10T23:01:00+06:00", -5)
            assert (await client.post("/decide", json=negative)).json() == {"error": "INVALID_FIELD"}

            valid3 = await client.post("/decide", json=transfer("VAL", 3, "2026-12-10T23:01:00+06:00", 100))
            assert valid3.json()["balance_after"] == 500

            unknown = transfer("VAL", 4, "2026-12-10T23:02:00+06:00", 10, account="A-9")
            assert (await client.post("/decide", json=unknown)).json() == {"error": "UNKNOWN_ACCOUNT"}

            valid4 = await client.post("/decide", json=transfer("VAL", 4, "2026-12-10T23:02:00+06:00", 100))
            assert valid4.status_code == 200
            assert valid4.json()["balance_after"] == 400

            ghost = await client.post("/decide", json=transfer("GHOST", 2, "2026-12-10T23:00:00+06:00", 5))
            assert ghost.json() == {"error": "UNKNOWN_SESSION"}

            bad_type = dict(transfer("VAL", 5, "2026-12-10T23:03:00+06:00", 5))
            bad_type["type"] = "NOPE"
            assert (await client.post("/decide", json=bad_type)).json() == {"error": "UNKNOWN_TYPE"}

            no_received = dict(transfer("VAL", 6, "2026-12-10T23:04:00+06:00", 5))
            del no_received["received_at"]
            assert (await client.post("/decide", json=no_received)).json() == {"error": "MISSING_FIELD"}

            malformed = await client.post("/decide", content=b"{not json")
            assert malformed.status_code == 400
            assert malformed.json() == {"error": "MALFORMED_JSON"}

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Hold capacity
# ---------------------------------------------------------------------------


def test_hold_capacity_overflow_becomes_approve():
    async def run():
        async with make_client() as client:
            await client.post(
                "/decide",
                json=start_event(
                    "CAP",
                    [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000}],
                    rules=[hold_rule()],
                    hold_capacity=1,
                ),
            )

            first = await client.post("/decide", json=transfer("CAP", 2, "2026-12-10T23:00:00+06:00", 1000))
            first_body = first.json()
            assert first_body["decision"] == "HOLD"
            assert first_body["reason_codes"] == ["ACCOUNT_TAKEOVER"]
            assert first_body["matched_rules"] == ["R-HOLD"]
            assert first_body["balance_after"] == 99000

            second = await client.post("/decide", json=transfer("CAP", 3, "2026-12-10T23:10:00+06:00", 1000))
            second_body = second.json()
            assert second_body["decision"] == "APPROVE"
            assert second_body["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
            assert second_body["matched_rules"] == ["R-HOLD"]
            assert second_body["balance_after"] == 98000

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Analyst verdicts
# ---------------------------------------------------------------------------


def test_analyst_verdicts_and_confirmed_fraud():
    async def run():
        async with make_client() as client:
            fact_text = "Hold it as mule activity and keep checking the rest."
            STUB[fact_text] = {
                "when": {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": False},
                "decision": "HOLD",
                "reason": "MULE_ACTIVITY",
                "freeze": False,
                "stop": False,
            }
            fact_rule = {"id": "R-FACT", "priority": 99, "enabled": True, "text": fact_text}

            await client.post(
                "/decide",
                json=start_event(
                    "VERDICT",
                    [
                        {"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                        {"account_id": "A-2", "customer_id": "C-2", "balance": 0},
                        {"account_id": "A-3", "customer_id": "C-3", "balance": 0},
                    ],
                    rules=[hold_rule(), fact_rule],
                ),
            )

            held_legit = await client.post(
                "/decide",
                json=transfer("VERDICT", 2, "2026-12-10T23:00:00+06:00", 5000, rail="INTERNAL", counterparty="A-2"),
            )
            assert held_legit.json()["decision"] == "HOLD"
            assert held_legit.json()["balance_after"] == 95000

            legit = await client.post("/decide", json=verdict("VERDICT", 3, "2026-12-10T23:05:00+06:00", 2, "LEGIT"))
            assert legit.status_code == 200
            assert legit.json()["decision"] == "ACK"

            held_fraud = await client.post(
                "/decide",
                json=transfer("VERDICT", 4, "2026-12-10T23:10:00+06:00", 3000, rail="INTERNAL", counterparty="A-3"),
            )
            assert held_fraud.json()["balance_after"] == 92000

            fraud = await client.post("/decide", json=verdict("VERDICT", 5, "2026-12-10T23:15:00+06:00", 4, "FRAUD"))
            assert fraud.status_code == 200

            after = await client.post(
                "/decide",
                json=transfer("VERDICT", 6, "2026-12-10T23:20:00+06:00", 1000, counterparty="A-3"),
            )
            body = after.json()
            assert body["facts"]["counterparty.confirmed_fraud"] is True
            # FRAUD released seq 4, so A-1 is back to 95000, then seq 6 holds 1000.
            assert body["balance_after"] == 94000

            # A-2 was credited exactly 5000 by the LEGIT verdict.
            too_much = await client.post(
                "/decide",
                json=transfer(
                    "VERDICT",
                    7,
                    "2026-12-10T23:25:00+06:00",
                    6000,
                    account="A-2",
                    customer={**CUSTOMER, "id": "C-2"},
                ),
            )
            assert too_much.json()["reason_codes"] == ["INSUFFICIENT_FUNDS"]
            exactly = await client.post(
                "/decide",
                json=transfer(
                    "VERDICT",
                    8,
                    "2026-12-10T23:30:00+06:00",
                    5000,
                    account="A-2",
                    customer={**CUSTOMER, "id": "C-2"},
                ),
            )
            assert exactly.json()["decision"] == "HOLD"
            assert exactly.json()["balance_after"] == 0

            # A-3 received nothing: the FRAUD verdict released the funds instead of crediting it.
            empty_receiver = await client.post(
                "/decide",
                json=transfer(
                    "VERDICT",
                    9,
                    "2026-12-10T23:35:00+06:00",
                    1,
                    account="A-3",
                    customer={**CUSTOMER, "id": "C-3"},
                ),
            )
            assert empty_receiver.json()["reason_codes"] == ["INSUFFICIENT_FUNDS"]

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Concurrency: no double spending
# ---------------------------------------------------------------------------


def test_concurrent_burst_no_double_spend():
    async def run():
        async with make_client() as client:
            await client.post(
                "/decide",
                json=start_event("RUSH", [{"account_id": "A-1", "customer_id": "C-1", "balance": 1000}]),
            )

            events = [
                transfer("RUSH", seq, f"2026-12-10T23:{seq:02d}:00+06:00", 300)
                for seq in range(2, 12)
            ]
            responses = await asyncio.gather(
                *(client.post("/decide", json=event) for event in events)
            )

            approved = sum(1 for response in responses if response.json()["decision"] == "APPROVE")
            assert approved == 3
            assert all(response.status_code == 200 for response in responses)
            assert responses[-1].json()["balance_after"] == 100

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Buffered events behind a dropped gap
# ---------------------------------------------------------------------------


def test_later_buffered_events_are_not_staled_by_a_dropped_gap():
    async def run():
        async with make_client() as client:
            await client.post(
                "/decide",
                json=start_event(
                    "MULTI",
                    [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000}],
                    gap=250,
                ),
            )
            assert (await client.post("/decide", json=login("MULTI", 2, "2026-12-10T23:00:00+06:00"))).status_code == 200

            # seq 3 is dropped. seq 5 arrives first, then seq 4; seq 5 therefore
            # hits the gap timeout first but must not skip past buffered seq 4.
            five = asyncio.create_task(
                client.post("/decide", json=login("MULTI", 5, "2026-12-10T23:02:00+06:00"))
            )
            await asyncio.sleep(0.03)
            four = asyncio.create_task(
                client.post("/decide", json=login("MULTI", 4, "2026-12-10T23:01:00+06:00"))
            )

            assert (await five).status_code == 200
            assert (await four).status_code == 200
            history = [entry["seq"] for entry in app.state.sessions.get("MULTI").history]
            assert history == [1, 2, 4, 5]

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Compilation failure semantics
# ---------------------------------------------------------------------------


def _bad_rule(rule_id="R-BAD", priority=1):
    return {"id": rule_id, "priority": priority, "enabled": True, "text": "A rule with no stub."}


def test_failed_session_start_keeps_session_and_uses_default():
    async def run():
        async with make_client() as client:
            started = await client.post(
                "/decide",
                json=start_event(
                    "BADSTART",
                    [{"account_id": "A-1", "customer_id": "C-1", "balance": 1000}],
                    rules=[_bad_rule()],
                ),
            )
            assert started.status_code == 422
            assert started.json() == {"error": "COMPILATION_FAILED"}

            body = (await client.post("/decide", json=transfer("BADSTART", 2, "2026-12-10T23:00:00+06:00", 100))).json()
            assert body["decision"] == "APPROVE"
            assert body["reason_codes"] == ["NONE"]
            assert body["matched_rules"] == []
            assert body["facts"] == {}
            assert body["balance_after"] == 900

    asyncio.run(run())


def test_failed_rules_update_keeps_previous_ruleset_and_replays_422():
    async def run():
        async with make_client() as client:
            started = await client.post(
                "/decide",
                json=start_event(
                    "BADUPDATE",
                    [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000}],
                    rules=[hold_rule()],
                ),
            )
            assert started.status_code == 200

            update = rules_update(
                "BADUPDATE", 2, "2026-12-10T22:40:00+06:00", [_bad_rule()]
            )
            failed = await client.post("/decide", json=update)
            assert failed.status_code == 422
            assert failed.json() == {"error": "COMPILATION_FAILED"}

            duplicate = await client.post("/decide", json=update)
            assert duplicate.status_code == 422
            assert duplicate.json() == {"error": "COMPILATION_FAILED"}

            body = (await client.post("/decide", json=transfer("BADUPDATE", 3, "2026-12-10T23:00:00+06:00", 100))).json()
            assert body["decision"] == "HOLD"
            assert body["matched_rules"] == ["R-HOLD"]

    asyncio.run(run())


def test_disabled_rules_are_skipped_completely():
    async def run():
        async with make_client() as client:
            disabled = {
                "id": "R-OFF",
                "priority": 1,
                "enabled": False,
                "text": "This disabled rule has no stub and must never be compiled.",
            }
            started = await client.post(
                "/decide",
                json=start_event(
                    "OFF",
                    [{"account_id": "A-1", "customer_id": "C-1", "balance": 1000}],
                    rules=[disabled],
                ),
            )
            assert started.status_code == 200
            assert started.json()["decision"] == "ACK"

            body = (await client.post("/decide", json=transfer("OFF", 2, "2026-12-10T23:00:00+06:00", 100))).json()
            assert body["decision"] == "APPROVE"
            assert body["matched_rules"] == []

    asyncio.run(run())


# ---------------------------------------------------------------------------
# f.tr_max_60m
# ---------------------------------------------------------------------------


def test_tr_max_60m_reads_only_earlier_transfers_of_the_account():
    async def run():
        async with make_client() as client:
            text = "Hold it as card testing and keep checking the rest."
            STUB[text] = {
                "when": {"fact": "f.tr_max_60m", "op": "gte", "value": 5000},
                "decision": "HOLD",
                "reason": "CARD_TESTING",
                "freeze": False,
                "stop": False,
            }
            rule = {"id": "R-TR", "priority": 10, "enabled": True, "text": text}
            await client.post(
                "/decide",
                json=start_event(
                    "TRMAX",
                    [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000}],
                    rules=[rule],
                ),
            )

            first = (await client.post("/decide", json=transfer("TRMAX", 2, "2026-12-10T23:00:00+06:00", 7000))).json()
            assert first["decision"] == "APPROVE"
            assert first["facts"]["f.tr_max_60m"] is None

            second = (await client.post("/decide", json=transfer("TRMAX", 3, "2026-12-10T23:10:00+06:00", 1000))).json()
            assert second["decision"] == "HOLD"
            assert second["facts"]["f.tr_max_60m"] == 7000

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Timestamp strictness and received_at ordering
# ---------------------------------------------------------------------------


def test_timestamp_format_and_received_at_order_are_strict():
    async def run():
        async with make_client() as client:
            await client.post(
                "/decide",
                json=start_event("TS", [{"account_id": "A-1", "customer_id": "C-1", "balance": 1000}]),
            )
            base = transfer("TS", 2, "2026-12-10T23:00:00+06:00", 10)

            for bad_ts in (
                "2026-12-10T23:00:00+05:00",
                "2026-12-10T23:00:00",
                "2026-12-10T23:00:00.500+06:00",
                "2026-12-10T25:00:00+06:00",
            ):
                event = dict(base)
                event["ts"] = bad_ts
                event["received_at"] = bad_ts
                response = await client.post("/decide", json=event)
                assert response.status_code == 400
                assert response.json() == {"error": "INVALID_FIELD"}

            before_ts = dict(base)
            before_ts["ts"] = "2026-12-10T23:01:00+06:00"
            before_ts["received_at"] = "2026-12-10T23:00:59+06:00"
            response = await client.post("/decide", json=before_ts)
            assert response.status_code == 400
            assert response.json() == {"error": "INVALID_FIELD"}

            valid = await client.post("/decide", json=base)
            assert valid.status_code == 200
            assert valid.json()["balance_after"] == 990

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Strictest matched decision and winning reasons
# ---------------------------------------------------------------------------


def test_strictest_matched_decision_wins_and_only_its_reasons_are_reported():
    async def run():
        async with make_client() as client:
            specs = [
                ("R-HOLD", 10, "Hold it as mule activity and keep checking the rest.", "HOLD", "MULE_ACTIVITY"),
                ("R-CARD", 20, "Decline it as card testing and keep checking the rest.", "DECLINE", "CARD_TESTING"),
                ("R-ATO", 30, "Decline it as an account takeover and keep checking the rest.", "DECLINE", "ACCOUNT_TAKEOVER"),
            ]
            rules = []
            for rule_id, priority, text, decision, reason in specs:
                STUB[text] = {
                    "when": {"all": []},
                    "decision": decision,
                    "reason": reason,
                    "freeze": False,
                    "stop": False,
                }
                rules.append({"id": rule_id, "priority": priority, "enabled": True, "text": text})

            await client.post(
                "/decide",
                json=start_event(
                    "STRICT",
                    [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000}],
                    rules=rules,
                ),
            )

            body = (await client.post("/decide", json=transfer("STRICT", 2, "2026-12-10T23:00:00+06:00", 1000))).json()
            assert body["decision"] == "DECLINE"
            assert body["matched_rules"] == ["R-HOLD", "R-CARD", "R-ATO"]
            assert body["reason_codes"] == ["CARD_TESTING", "ACCOUNT_TAKEOVER"]
            assert body["balance_after"] == 100000
            assert body["actions"] == []

    asyncio.run(run())


def test_stop_rule_still_truncates_evaluation():
    async def run():
        async with make_client() as client:
            approve_text = "Approve it with no fraud reason and don't check any further rules."
            decline_text = "Decline it as card testing and keep checking the rest."
            STUB[approve_text] = {
                "when": {"all": []},
                "decision": "APPROVE",
                "reason": "NONE",
                "freeze": False,
                "stop": True,
            }
            STUB[decline_text] = {
                "when": {"all": []},
                "decision": "DECLINE",
                "reason": "CARD_TESTING",
                "freeze": False,
                "stop": False,
            }
            rules = [
                {"id": "R-STOP", "priority": 10, "enabled": True, "text": approve_text},
                {"id": "R-DECLINE", "priority": 20, "enabled": True, "text": decline_text},
            ]

            await client.post(
                "/decide",
                json=start_event(
                    "STOP",
                    [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000}],
                    rules=rules,
                ),
            )

            body = (await client.post("/decide", json=transfer("STOP", 2, "2026-12-10T23:00:00+06:00", 1000))).json()
            assert body["decision"] == "APPROVE"
            assert body["matched_rules"] == ["R-STOP"]
            assert body["reason_codes"] == ["NONE"]
            assert body["balance_after"] == 99000

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Resource bounds
# ---------------------------------------------------------------------------


def test_body_limit_rejects_oversized_payloads(monkeypatch):
    from nightwatch.api import routes

    monkeypatch.setattr(routes, "MAX_BODY_BYTES", 64)

    async def run():
        async with make_client() as client:
            response = await client.post("/decide", content=b'{"x":"' + b"a" * 100 + b'"}')
            assert response.status_code == 413
            assert response.json() == {"error": "PAYLOAD_TOO_LARGE"}

    asyncio.run(run())


def test_session_store_cap(monkeypatch):
    import nightwatch.session as session_module

    monkeypatch.setattr(session_module, "MAX_SESSIONS", 1)

    async def run():
        async with make_client() as client:
            accounts = [{"account_id": "A-1", "customer_id": "C-1", "balance": 1000}]
            assert (await client.post("/decide", json=start_event("S-ONE", accounts))).status_code == 200
            second = await client.post("/decide", json=start_event("S-TWO", accounts))
            assert second.status_code == 503
            assert second.json() == {"error": "SERVICE_BUSY"}

    asyncio.run(run())


def test_ruleset_size_limits():
    def rule(rule_id, prio, text="Short disabled rule."):
        return {"id": rule_id, "priority": prio, "enabled": False, "text": text}

    async def run():
        async with make_client() as client:
            accounts = [{"account_id": "A-1", "customer_id": "C-1", "balance": 1000}]

            too_many = [rule(f"R-{i}", i) for i in range(51)]
            response = await client.post(
                "/decide", json=start_event("CAPR", accounts, rules=too_many)
            )
            assert response.status_code == 400
            assert response.json() == {"error": "INVALID_FIELD"}

            long_text = [rule("R-LONG", 1, "x" * 4001)]
            response = await client.post(
                "/decide", json=start_event("CAPR", accounts, rules=long_text)
            )
            assert response.status_code == 400
            assert response.json() == {"error": "INVALID_FIELD"}

            at_limit = [rule(f"R-{i}", i) for i in range(50)]
            response = await client.post(
                "/decide", json=start_event("CAPR", accounts, rules=at_limit)
            )
            assert response.status_code == 200

    asyncio.run(run())
