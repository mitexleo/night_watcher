"""Night Watch HTTP service: FastAPI app exposing GET /health and POST /decide."""

from __future__ import annotations

import json

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

load_dotenv()

import compiler  # noqa: E402
import engine  # noqa: E402
from models import (  # noqa: E402
    MONEY_IN_TYPES,
    MONEY_OUT_TYPES,
    MONEY_TYPES,
    ApiError,
    parse_ts,
    validate_event,
)
from session import SessionState, canonical_hash  # noqa: E402

# In-memory registry. The service must run with a single worker.
sessions: dict[str, SessionState] = {}

app = FastAPI(title="Night Watch")


@app.exception_handler(ApiError)
async def _handle_api_error(request: Request, exc: ApiError):
    return JSONResponse({"error": exc.code}, status_code=exc.status)


@app.exception_handler(Exception)
async def _handle_unexpected(request: Request, exc: Exception):
    return JSONResponse({"error": "INTERNAL_ERROR"}, status_code=500)


@app.get("/health")
async def health():
    return {"status": "ok"}


def _unknown_account(event: dict, state: SessionState):
    if event["type"] not in MONEY_TYPES:
        return None
    if event.get("account_id") not in state.accounts:
        return "UNKNOWN_ACCOUNT"
    if event["type"] == "TRANSFER" and event.get("rail") == "INTERNAL":
        if event["counterparty"]["account_id"] not in state.accounts:
            return "UNKNOWN_ACCOUNT"
    return None


async def _dispatch(state: SessionState, event: dict, ts, seq: int):
    event_type = event["type"]

    if event_type == "RULES_UPDATE":
        raw_rules = event["rules"]
        try:
            compiled = await compiler.compile_ruleset(raw_rules)
        except compiler.CompilationError:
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


def _new_session(obj: dict) -> SessionState:
    config = obj["config"]
    accounts = {
        account["account_id"]: {
            "customer_id": account["customer_id"],
            "balance": account["balance"],
        }
        for account in config["accounts"]
    }
    state = SessionState(obj["session_id"], config, accounts)
    default = config["rules"]["default"]
    state.default = {"decision": default["decision"], "reason": default["reason"]}
    return state


@app.post("/decide")
async def decide(request: Request):
    raw_body = await request.body()
    try:
        obj = json.loads(raw_body)
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "MALFORMED_JSON"}, status_code=400)
    if not isinstance(obj, dict):
        return JSONResponse({"error": "MALFORMED_JSON"}, status_code=400)

    try:
        validate_event(obj)
    except ApiError as exc:
        return JSONResponse({"error": exc.code}, status_code=exc.status)

    payload_hash = canonical_hash(obj)
    ts = parse_ts(obj["ts"])
    event_type = obj["type"]
    seq = obj["seq"]

    if event_type == "SESSION_START":
        session_id = obj["session_id"]
        state = sessions.get(session_id)
        if state is None:
            state = _new_session(obj)
            sessions[session_id] = state
        start_config = obj["config"]

        async def start_handler():
            raw_rules = start_config["rules"]
            default = raw_rules["default"]
            state.default = {"decision": default["decision"], "reason": default["reason"]}
            try:
                compiled = await compiler.compile_ruleset(raw_rules)
            except compiler.CompilationError:
                state.rules = []
                body = {"error": "COMPILATION_FAILED"}
                state.record(seq, obj, ts, body)
                return 422, body
            state.rules = compiled
            body = engine.ack()
            state.record(seq, obj, ts, body)
            return 200, body

        status, body = await state.ingest(seq, payload_hash, start_handler)
        return JSONResponse(body, status_code=status)

    state = sessions.get(obj["session_id"])
    if state is None:
        return JSONResponse({"error": "UNKNOWN_SESSION"}, status_code=400)

    account_error = _unknown_account(obj, state)
    if account_error is not None:
        return JSONResponse({"error": account_error}, status_code=400)

    async def handler():
        status, body = await _dispatch(state, obj, ts, seq)
        state.record(seq, obj, ts, body)
        return status, body

    status, body = await state.ingest(seq, payload_hash, handler)
    return JSONResponse(body, status_code=status)
