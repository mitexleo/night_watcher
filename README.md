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
| `main.py` | Thin ASGI entrypoint (`app`) so `uvicorn main:app` keeps working |
| `nightwatch/main.py` | FastAPI app factory, lifespan/prewarm, router wiring |
| `nightwatch/api/routes.py` | `GET /health`, `POST /decide`, raw JSON parsing, dispatch |
| `nightwatch/models.py` | Envelope + event-type validation, exact `400` error codes |
| `nightwatch/session.py` | Session store, per-session state, idempotency, `409`s, gap buffer |
| `nightwatch/compiler.py` | English → AST (LLM + cache + deterministic validation/outcome enforcement) |
| `nightwatch/features.py` | 8 built-in facts and every `f.*` feature from the keyword table |
| `nightwatch/engine.py` | AST evaluator, 7-step money pipeline, holds, freezes, analyst verdicts |
| `nightwatch/settings.py` | `pydantic-settings` configuration from environment / `.env` |
| `tests/test_night0.py` | Night 0 replay plus edge-case tests |
| `scripts/e2e_night0.py` | Live HTTP replay against a running service (real LLM) |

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

LLM_TIMEOUT_S=6.5
LLM_REASONING_EFFORT=minimal
LLM_MAX_TOKENS=1024
LLM_PREWARM=true
```

Muse Ember is a reasoning-first model and its free OpenRouter endpoint **requires**
reasoning. `LLM_REASONING_EFFORT=minimal` keeps a compile around 2–4s while still
producing a correct AST; higher efforts push `SESSION_START` past the 8s budget.
Set the value to empty to omit the parameter when using a non-reasoning model.

`LLM_PREWARM=true` sends one tiny background request at startup, so the first
night does not pay the provider's cold-start penalty. `LLM_TIMEOUT_S` is a hard
wall-clock cap on a single rule compile (including one retry when budget allows).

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

## Live end-to-end

Unit tests stub the LLM. To exercise the real compiler, start the service and
replay Night 0 over HTTP:

```bash
.venv/bin/uvicorn main:app --host 127.0.0.1 --port 8000 --workers 1 &
.venv/bin/python scripts/e2e_night0.py --base-url http://127.0.0.1:8000
```

The script sends the out-of-order wave with the highest `seq` first, checks
`status`, `decision`, `reason_codes`, `matched_rules`, `actions`, and compares
`balance_after`/`facts` when present. It prints per-request latency and exits
non-zero on any mismatch. It also works against a container or a deployed URL
(`BASE_URL=https://... python scripts/e2e_night0.py`).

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

## Docker Compose

Copy `.env.example` to `.env`, add `LLM_API_KEY`, then:

```bash
docker compose up --build -d
docker compose ps
curl -s localhost:8000/health
```

Follow logs and stop the stack:

```bash
docker compose logs -f night-watch
docker compose down
```

`PORT` is honored by both the published port and the container's Uvicorn
command:

```bash
PORT=8080 docker compose up --build -d
```

## Docker

The image installs dependencies with `uv`, runs as a non-root user, exposes
`8000`, and includes a `/health` `HEALTHCHECK`. `.env` is **not** baked into the
image; inject configuration at runtime.

```bash
docker build -t night-watch .
docker run --rm -p 8000:8000 --env-file .env night-watch
```

`PORT` overrides the listen port inside the container:

```bash
docker run --rm -p 8080:8080 -e PORT=8080 --env-file .env night-watch
```

Verify the container end-to-end:

```bash
.venv/bin/python scripts/e2e_night0.py --base-url http://127.0.0.1:8000
```

The command is always
`uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1`: session
state is in memory, so exactly one worker is required. On a container platform,
set `LLM_API_KEY` (plus any optional variables from `.env.example`) as service
environment variables and route traffic to the container port.
