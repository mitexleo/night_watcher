#!/usr/bin/env python3
"""Replay the Night 0 practice night against a *running* Night Watch service.

Usage:
    python scripts/e2e_night0.py --base-url http://127.0.0.1:8000
    BASE_URL=https://my-service.example python scripts/e2e_night0.py

This talks HTTP to the real service (including the real LLM compiler), unlike
the pytest suite which stubs the model.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
import time
from pathlib import Path

import httpx

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_NIGHT = PROJECT_ROOT / "problem_set" / "Night_Watch_Night_0.json"

GRADED_KEYS = ("decision", "reason_codes", "matched_rules", "actions")


async def wait_until_healthy(client: httpx.AsyncClient, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with contextlib.suppress(Exception):
            response = await client.get("/health")
            if response.status_code == 200 and response.json().get("status") == "ok":
                return
        await asyncio.sleep(1)
    raise SystemExit(f"service did not become healthy within {timeout_s:.0f}s")


def compare(delivery: dict, response: httpx.Response) -> list[str]:
    seq = delivery["event"]["seq"]
    expected = delivery["body"]
    errors: list[str] = []

    if response.status_code != delivery["status"]:
        errors.append(f"status {response.status_code} != {delivery['status']}")
    try:
        body = response.json()
    except Exception:  # noqa: BLE001
        errors.append("response body is not JSON")
        return errors

    for key in GRADED_KEYS:
        if body.get(key) != expected.get(key):
            errors.append(f"{key}={body.get(key)!r} != {expected.get(key)!r}")
    for key in ("balance_after", "facts"):
        if key in expected and body.get(key) != expected[key]:
            errors.append(f"{key}={body.get(key)!r} != {expected[key]!r}")
    if errors:
        errors.insert(0, f"seq {seq} ({delivery['event']['type']})")
    return errors


async def replay(base_url: str, night_path: Path, health_timeout: float) -> int:
    deliveries = json.loads(night_path.read_text())["deliveries"]
    checked = 0
    failures = 0

    timeout = httpx.Timeout(9.0)
    limits = httpx.Limits(max_connections=100, max_keepalive_connections=100)
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout, limits=limits) as client:
        await wait_until_healthy(client, health_timeout)

        index = 0
        while index < len(deliveries):
            delivery = deliveries[index]
            if delivery.get("wave") == "ooo":
                block = delivery.get("block")
                group = []
                next_index = index
                while (
                    next_index < len(deliveries)
                    and deliveries[next_index].get("wave") == "ooo"
                    and deliveries[next_index].get("block") == block
                ):
                    group.append(deliveries[next_index])
                    next_index += 1

                # Send the highest seq first to exercise the gap buffer.
                ordered = sorted(group, key=lambda item: -item["event"]["seq"])
                started = time.monotonic()
                responses = await asyncio.gather(
                    *(client.post("/decide", json=item["event"]) for item in ordered)
                )
                elapsed = time.monotonic() - started
                for item, response in zip(ordered, responses):
                    checked += 1
                    errors = compare(item, response)
                    if errors:
                        failures += 1
                        print("FAIL " + " | ".join(errors))
                print(f"seq wave block {block}: {len(group)} events in {elapsed:.2f}s")
                index = next_index
                continue

            started = time.monotonic()
            response = await client.post("/decide", json=delivery["event"])
            elapsed = time.monotonic() - started
            checked += 1
            errors = compare(delivery, response)
            if errors:
                failures += 1
                print("FAIL " + " | ".join(errors))
            else:
                decision = response.json().get("decision")
                print(f"seq {delivery['event']['seq']:>2} {response.status_code} {decision:<7} {elapsed:.2f}s")
            index += 1

    passed = checked - failures
    print(f"\n{passed}/{checked} deliveries matched")
    return 0 if failures == 0 else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url",
        default=os.environ.get("BASE_URL", "http://127.0.0.1:8000"),
        help="Base URL of the running service",
    )
    parser.add_argument(
        "--night",
        default=os.environ.get("NIGHT0_PATH", str(DEFAULT_NIGHT)),
        help="Path to Night_Watch_Night_0.json",
    )
    parser.add_argument("--health-timeout", type=float, default=90.0)
    args = parser.parse_args()

    night_path = Path(args.night)
    if not night_path.exists():
        raise SystemExit(f"practice night not found: {night_path}")

    sys.exit(asyncio.run(replay(args.base_url, night_path, args.health_timeout)))


if __name__ == "__main__":
    main()
