"""Per-session isolated state, idempotency and out-of-order buffering."""

from __future__ import annotations

import asyncio
import hashlib
import json

MAX_SESSIONS = 10_000
MAX_EVENTS_PER_SESSION = 10_000


def canonical_hash(obj) -> str:
    """Stable hash of a JSON payload, ignoring the unordered received_at field."""
    if isinstance(obj, dict):
        obj = {key: value for key, value in obj.items() if key != "received_at"}
    encoded = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class SessionStore:
    """In-memory registry of sessions, one process-wide instance."""

    def __init__(self) -> None:
        self._sessions: dict[str, SessionState] = {}

    def get(self, session_id: str) -> SessionState | None:
        return self._sessions.get(session_id)

    def add(self, state: SessionState) -> bool:
        if state.session_id not in self._sessions and len(self._sessions) >= MAX_SESSIONS:
            return False
        self._sessions[state.session_id] = state
        return True

    def clear(self) -> None:
        self._sessions.clear()

    def __len__(self) -> int:
        return len(self._sessions)


class SessionState:
    """All mutable state for one simulated night (one ``session_id``)."""

    def __init__(self, session_id: str, config: dict, accounts: dict) -> None:
        self.session_id = session_id
        self.config = config
        self.accounts = accounts  # account_id -> {"customer_id", "balance"}

        # Money state
        self.balances = {aid: acc["balance"] for aid, acc in accounts.items()}
        self.frozen: set[str] = set()
        self.hold_counts: dict[str, int] = {}  # Dhaka hour key -> final holds
        self.holds: dict[int, dict] = {}  # seq -> open hold record
        self.confirmed_fraud_payees: set[str] = set()

        # History: every valid, non-duplicate processed event in seq order.
        self.history: list[dict] = []
        self.processed: dict[int, dict] = {}

        # Idempotency / ordering
        self.cache: dict[int, tuple[str, int, dict]] = {}
        self.next_seq = 1
        self.condition = asyncio.Condition()
        self.waiters: set[int] = set()
        self.gap_timeout_s = float(config.get("gap_timeout_ms", 1500)) / 1000.0

        # Live compiled ruleset
        self.rules: list[dict] = []
        self.default = {"decision": "APPROVE", "reason": "NONE"}

    # -- helpers -----------------------------------------------------------

    def record(self, seq: int, event: dict, ts, body: dict) -> None:
        """Append a processed event to history. Called once, never for duplicates."""
        decision = body.get("decision") if isinstance(body, dict) else None
        self.history.append(
            {"seq": seq, "event": event, "ts": ts, "type": event["type"], "decision": decision}
        )
        self.processed[seq] = {
            "type": event["type"],
            "event": event,
            "ts": ts,
            "decision": decision,
        }

    # -- ordering / idempotency -------------------------------------------

    async def ingest(self, seq: int, payload_hash: str, handler):
        """Run ``handler`` for ``seq`` in order, exactly once.

        ``handler`` is an async callable returning ``(status, body)``.  It is
        executed while the session lock is held, so processing is serialized.
        """
        async with self.condition:
            # Already processed: replay the exact prior response or reject.
            if seq in self.cache:
                return self._replay(seq, payload_hash)
            if seq > MAX_EVENTS_PER_SESSION:
                return 429, {"error": "TOO_MANY_EVENTS"}

            if seq < self.next_seq:
                return 409, {"error": "STALE_SEQ"}

            if seq > self.next_seq:
                loop = asyncio.get_running_loop()
                self.waiters.add(seq)
                try:
                    while seq > self.next_seq:
                        if seq in self.cache:
                            return self._replay(seq, payload_hash)
                        if seq < self.next_seq:
                            return 409, {"error": "STALE_SEQ"}

                        deadline = loop.time() + self.gap_timeout_s
                        while seq > self.next_seq:
                            if seq in self.cache:
                                return self._replay(seq, payload_hash)
                            if seq < self.next_seq:
                                return 409, {"error": "STALE_SEQ"}
                            remaining = deadline - loop.time()
                            if remaining <= 0:
                                break
                            try:
                                await asyncio.wait_for(self.condition.wait(), remaining)
                            except TimeoutError:
                                pass

                        if seq <= self.next_seq:
                            break

                        # The event at next_seq never arrived. Skip only the
                        # missing head and advance to the smallest buffered
                        # seq, so a present event is never marked stale behind
                        # a dropped one.
                        smallest = min(
                            (waiting for waiting in self.waiters if waiting >= self.next_seq),
                            default=seq,
                        )
                        self.next_seq = smallest
                        self.condition.notify_all()
                        if self.next_seq < seq:
                            # A smaller buffered event now owns the lock. Let
                            # it process before this request re-checks.
                            try:
                                await asyncio.wait_for(
                                    self.condition.wait(), self.gap_timeout_s
                                )
                            except TimeoutError:
                                pass
                finally:
                    self.waiters.discard(seq)

                if seq in self.cache:
                    return self._replay(seq, payload_hash)
                if seq < self.next_seq:
                    return 409, {"error": "STALE_SEQ"}

            status, body = await handler()
            self.cache[seq] = (payload_hash, status, body)
            self.next_seq = seq + 1
            self.condition.notify_all()
            return status, body

    def _replay(self, seq: int, payload_hash: str):
        cached_hash, status, body = self.cache[seq]
        if cached_hash != payload_hash:
            return 409, {"error": "PAYLOAD_MISMATCH"}
        return status, body
