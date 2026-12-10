# Night Watch

A real-time fraud rule engine for **Byte City AI Hackathon — Mission 01**.

Night Watch ingests a stream of banking events for many simulated "nights" and
answers each one synchronously with a decision. Rules arrive mid-night as
natural English; the service compiles them to a strict JSON AST with an LLM and
then evaluates everything **deterministically** in Python.

- **Hybrid compilation** — the LLM is called only on `SESSION_START` and
  `RULES_UPDATE`, only for rule texts not already cached, and its output is
  validated and corrected in code.
- **Deterministic engine** — ordering, ledger state, feature computation and
  rule evaluation never depend on a model.
- **Per-session isolation** — one in-memory `SessionState` per `session_id`,
  serialized by an `asyncio.Condition`.

## Layout

| File | Responsibility |
| --- | --- |
| `main.py` | FastAPI app, `GET /health`, `POST /decide`, raw JSON parsing, dispatch |
| `models.py` | Envelope + event-type validation, exact `400` error codes |
| `session.py` | Per-session state, idempotency cache, `409`s, out-of-order buffer |
| `compiler.py` | English → AST (LLM + cache + deterministic validation/outcome enforcement) |
| `features.py` | 8 built-in facts and every `f.*` feature from the keyword table |
| `engine.py` | AST evaluator, 7-step money pipeline, holds, freezes, analyst verdicts |
| `tests/test_night0.py` | Night 0 replay plus edge-case tests |

## Setup

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv venv
uv pip install -r requirements.txt
```

### API key

The compiler calls an OpenAI-compatible endpoint (OpenRouter by default). Put
your key in `.env`:

```dotenv
LLM_API_KEY=sk-or-...
LLM_MODEL=meta/muse-ember-1.1:free
LLM_BASE_URL=https://openrouter.ai/api/v1
```

Without a key, rule compilation fails and `SESSION_START` / `RULES_UPDATE`
return `422 COMPILATION_FAILED`. The test suite stubs the LLM and does not need
a key.

## Run

```bash
.venv/bin/uvicorn main:app --host 0.0.0.0 --port 8000 --workers 1
```

> **One worker only.** All state is in memory. Running multiple workers would
> split sessions across processes and break correctness.

Health check:

```bash
curl -s localhost:8000/health
# {"status":"ok"}
```

## API

### `GET /health` → `200 {"status": "ok"}`

### `POST /decide`

Accepts one event as JSON and returns one decision. Every event type uses this
route.

```bash
curl -s localhost:8000/decide -H 'content-type: application/json' -d '{
  "session_id": "S-1", "seq": 1, "type": "SESSION_START",
  "ts": "2026-12-10T22:30:00+06:00",
  "received_at": "2026-12-10T22:30:00+06:00",
  "config": { "...": "see the problem statement" }
}'
```

A money event returns:

```json
{
  "decision": "HOLD",
  "reason_codes": ["ACCOUNT_TAKEOVER"],
  "matched_rules": ["R-ATO-03"],
  "actions": [],
  "balance_after": 65000,
  "facts": {"f.mins_since_sim_swap": 15, "counterparty.is_new": true},
  "explanation": "HOLD by R-ATO-03 (ACCOUNT_TAKEOVER); facts: ..."
}
```

Non-money events return:

```json
{"decision":"ACK","reason_codes":["NONE"],"matched_rules":[],"actions":[]}
```

### Errors

| Status | `error` | When |
| --- | --- | --- |
| 400 | `MALFORMED_JSON` | Body is not a JSON object |
| 400 | `MISSING_FIELD` | A required field is absent or `null` |
| 400 | `INVALID_FIELD` | Wrong type or impossible value |
| 400 | `UNKNOWN_TYPE` | Unknown event `type` |
| 400 | `UNKNOWN_SESSION` | No `SESSION_START` for this `session_id` |
| 400 | `UNKNOWN_ACCOUNT` | Money account not in `config.accounts` |
| 409 | `PAYLOAD_MISMATCH` | Same `seq`, different payload |
| 409 | `STALE_SEQ` | `seq` already given up |
| 422 | `COMPILATION_FAILED` | Ruleset could not be compiled |

A `400` never mutates state and never consumes a `seq`. A `422` does consume it.

## How a night is processed

1. Requests are validated before any state is touched.
2. Each session keeps `next_seq`. An event with a higher `seq` waits on the
   session condition until the gap closes or `config.gap_timeout_ms`
   (1500 ms) expires. On expiry the night skips the gap; the missing event is
   `409 STALE_SEQ` if it arrives later.
3. Every processed `seq` is cached with `(payload_hash, status, body)`. Duplicate
   deliveries replay the exact original response; mismatches get
   `409 PAYLOAD_MISMATCH`.
4. Money events run the strict pipeline: money-in → frozen → insufficient funds
   → rules → hold capacity → freeze → apply.
5. `facts` contains every built-in fact and `f.*` feature referenced by an
   enabled live rule, with `null` for missing values.

## Rules

`compiler.py` sends each uncached rule text to the LLM with the full keyword
table, AST schema, operator semantics and wording conventions. The result is
then checked deterministically:

- the `when` AST must be well-formed (≤ 5 levels, known operators, correct
  value types);
- `decision`, `reason`, `freeze` and `stop` are re-derived from the rule text;
- rules are sorted by `(priority, id)`.

Compiled rules are cached by `sha256(text)` for the lifetime of the process.

## Tests

```bash
.venv/bin/python -m pytest -q
```

Coverage includes:

- full Night 0 replay, including the out-of-order `[4, 3]` wave;
- duplicate replay after `RULES_UPDATE` and `PAYLOAD_MISMATCH`;
- dropped `seq` timing out, then `STALE_SEQ`;
- `400`s not mutating balance or consuming `seq`;
- hold-capacity overflow → `APPROVE` with `HOLD_CAPACITY_EXCEEDED`;
- `ANALYST_VERDICT` release/capture, INTERNAL credit and confirmed fraud;
- concurrent bursts without double spending.

The Night 0 file is loaded from `problem_set/Night_Watch_Night_0.json`
(gitignored). Set `NIGHT0_PATH` to point elsewhere, or the replay test skips if
the file is absent.

## Docker

```bash
docker build -t night-watch .
docker run -p 8000:8000 --env-file .env night-watch
```

The container starts exactly one Uvicorn worker.
