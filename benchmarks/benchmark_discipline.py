"""Small, dependency-free helpers shared by benchmark runners."""

from __future__ import annotations

import hashlib
from typing import Sequence


MIN_PAIRED_RUNS = 6


def abba_schedule(left: str, right: str, pairs: int) -> list[str]:
    """Return an ABBA schedule with exactly ``pairs`` observations per side."""
    if pairs < 1:
        raise ValueError("pairs must be positive")
    schedule: list[str] = []
    while len(schedule) < pairs * 2:
        schedule.extend((left, right, right, left))
    return schedule[: pairs * 2]


def stdout_sha256(stdout: bytes | str) -> str:
    """Hash the exact deterministic stdout payload emitted by a specimen."""
    data = stdout.encode() if isinstance(stdout, str) else stdout
    return hashlib.sha256(data).hexdigest()


def verify_stdout_sha256(
    stdout: bytes | str, expected: str | None = None
) -> str:
    digest = stdout_sha256(stdout)
    if expected is not None and digest != expected:
        raise ValueError(f"stdout SHA-256 changed: got {digest}, expected {expected}")
    return digest


def paired_status(pair_count: int, minimum: int = MIN_PAIRED_RUNS) -> dict[str, object]:
    if pair_count < minimum:
        return {
            "status": "Inconclusive",
            "paired_runs": pair_count,
            "minimum_paired_runs": minimum,
            "reason": f"requires at least {minimum} paired runs",
        }
    return {
        "status": "Pass",
        "paired_runs": pair_count,
        "minimum_paired_runs": minimum,
    }


def ensure_unique_profiles(profiles: Sequence[str]) -> tuple[str, ...]:
    result = tuple(profiles)
    if len(result) != 2 or result[0] == result[1]:
        raise ValueError("ABBA requires two distinct profiles")
    return result
