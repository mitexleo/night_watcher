"""HTTP routes for the Night Watch service."""

from __future__ import annotations

import json
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from .. import compiler, engine
from ..errors import ApiError
from ..models import (
    MONEY_IN_TYPES,
    MONEY_OUT_TYPES,
    MONEY_TYPES,
    parse_ts,
    validate_event,
)
from ..session import SessionState, SessionStore, canonical_hash

logger = logging.getLogger(__name__)

router = APIRouter()

# A valid night event is a few KB. This bounds memory before JSON parsing.
MAX_BODY_BYTES = 1_000_000


def get_store(request: Request) -> SessionStore:
    """Return the process-wide session store held on ``app.state``."""
    return request.app.state.sessions


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


def _unknown_account(event: dict, state: SessionState) -> str | None:
    if event["type"] not in MONEY_TYPES:
        return None
    if event.get("account_id") not in state.accounts:
        return "UNKNOWN_ACCOUNT"
    if (
        event["type"] == "TRANSFER"
        and event.get("rail") == "INTERNAL"
        and event["counterparty"]["account_id"] not in state.accounts
    ):
        return "UNKNOWN_ACCOUNT"
    return None


def _new_session(event: dict) -> SessionState:
    config = event["config"]
    accounts = {
        account["account_id"]: {
            "customer_id": account["customer_id"],
            "balance": account["balance"],
        }
        for account in config["accounts"]
    }
    state = SessionState(event["session_id"], config, accounts)
    default = config["rules"]["default"]
    state.default = {"decision": default["decision"], "reason": default["reason"]}
    return state


async def _dispatch(state: SessionState, event: dict, ts, seq: int):
    event_type = event["type"]

    if event_type == "RULES_UPDATE":
        raw_rules = event["rules"]
        try:
            compiled = await compiler.compile_ruleset(raw_rules)
        except compiler.CompilationError as exc:
            logger.warning("ruleset %s failed: %s", raw_rules.get("version"), exc)
            return 422, {"error": "COMPILATION_FAILED"}
        state.rules = compiled
        state.default = {
            "decision": raw_rules["default"]["decision"],
            "reason": raw_rules["default"]["reason"],
        }
        return 200, engine.ack()

    if event_type == "SESSION_END":
        return 200, engine.ack()

    if event_type in MONEY_IN_TYPES:
        return engine.process_money_in(state, event, ts, seq)

    if event_type in MONEY_OUT_TYPES:
        account = event["account_id"]
        if account in state.frozen:
            return engine.decline_system(state, event, "ACCOUNT_FROZEN")
        if state.balances.get(account, 0) < event["amount"]:
            return engine.decline_system(state, event, "INSUFFICIENT_FUNDS")
        return engine.process_money_out(state, event, ts, seq)

    if event_type == "ANALYST_VERDICT":
        engine.apply_verdict(state, event, ts, seq)
        return 200, engine.ack()

    return 200, engine.ack()


@router.post("/decide")
async def decide(
    request: Request,
    store: Annotated[SessionStore, Depends(get_store)],
) -> JSONResponse:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            return JSONResponse({"error": "PAYLOAD_TOO_LARGE"}, status_code=413)
    try:
        event = json.loads(bytes(body))
    except Exception:  # noqa: BLE001 - any parse failure is MALFORMED_JSON
        return JSONResponse({"error": "MALFORMED_JSON"}, status_code=400)
    if not isinstance(event, dict):
        return JSONResponse({"error": "MALFORMED_JSON"}, status_code=400)

    try:
        validate_event(event)
    except ApiError as exc:
        return JSONResponse({"error": exc.code}, status_code=exc.status_code)

    payload_hash = canonical_hash(event)
    ts = parse_ts(event["ts"])
    event_type = event["type"]
    seq = event["seq"]

    if event_type == "SESSION_START":
        state = store.get(event["session_id"])
        if state is None:
            state = _new_session(event)
            if not store.add(state):
                return JSONResponse({"error": "SERVICE_BUSY"}, status_code=503)
        start_config = event["config"]

        async def start_handler():
            raw_rules = start_config["rules"]
            default = raw_rules["default"]
            state.default = {"decision": default["decision"], "reason": default["reason"]}
            try:
                compiled = await compiler.compile_ruleset(raw_rules)
            except compiler.CompilationError as exc:
                logger.warning("ruleset %s failed: %s", raw_rules.get("version"), exc)
                state.rules = []
                body = {"error": "COMPILATION_FAILED"}
                state.record(seq, event, ts, body)
                return 422, body
            state.rules = compiled
            body = engine.ack()
            state.record(seq, event, ts, body)
            return 200, body

        status, body = await state.ingest(seq, payload_hash, start_handler)
        return JSONResponse(body, status_code=status)

    state = store.get(event["session_id"])
    if state is None:
        return JSONResponse({"error": "UNKNOWN_SESSION"}, status_code=400)

    account_error = _unknown_account(event, state)
    if account_error is not None:
        return JSONResponse({"error": account_error}, status_code=400)

    async def handler():
        status, body = await _dispatch(state, event, ts, seq)
        state.record(seq, event, ts, body)
        return status, body

    status, body = await state.ingest(seq, payload_hash, handler)
    return JSONResponse(body, status_code=status)
