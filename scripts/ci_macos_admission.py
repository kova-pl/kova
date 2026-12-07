#!/usr/bin/env python3
"""Bound how long Nightly waits for active CI runs before admitting macOS."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from dataclasses import dataclass
from typing import Callable, Sequence


CI_WORKFLOW_FILE = "ci.yml"
ACTIVE_STATUSES = ("in_progress", "queued")
MAX_WAIT_SECONDS = 1200
POLL_INTERVAL_SECONDS = 45
REQUEST_TIMEOUT_SECONDS = 30.0


class AdmissionError(RuntimeError):
    """The GitHub API query for active CI runs failed."""


class _AdmissionDeadlineReached(RuntimeError):
    """The next API query would start after the bounded admission deadline."""

    def __init__(self, active_runs: tuple[ActiveRun, ...]):
        super().__init__("macOS admission deadline reached")
        self.active_runs = active_runs


@dataclass(frozen=True)
class ActiveRun:
    id: int
    status: str
    event: str | None
    branch: str | None

    def describe(self) -> str:
        details = [self.status]
        if self.event:
            details.append(self.event)
        if self.branch:
            details.append(self.branch)
        return f"{self.id} ({', '.join(details)})"


@dataclass(frozen=True)
class AdmissionResult:
    admitted: bool
    deferred_seconds: int
    active_runs: tuple[ActiveRun, ...]
    api_error: str | None
    cap_expired: bool


def _run_records(payload: object) -> list[dict[str, object]]:
    if isinstance(payload, dict):
        runs = payload.get("workflow_runs")
        if isinstance(runs, list):
            return [record for record in runs if isinstance(record, dict)]
        if isinstance(payload.get("id"), int):
            return [payload]
        return []
    if isinstance(payload, list):
        records: list[dict[str, object]] = []
        for entry in payload:
            records.extend(_run_records(entry))
        return records
    return []


def active_ci_runs(
    repository: str,
    *,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    workflow: str = CI_WORKFLOW_FILE,
    request_timeout: float = REQUEST_TIMEOUT_SECONDS,
    deadline: float | None = None,
    monotonic: Callable[[], float] | None = None,
) -> tuple[ActiveRun, ...]:
    """Return the in-progress and queued runs for the CI workflow."""
    if not repository:
        raise AdmissionError("GITHUB_REPOSITORY is not set")
    run = subprocess.run if run is None else run
    monotonic = time.monotonic if monotonic is None else monotonic

    active: dict[int, ActiveRun] = {}
    for status in ACTIVE_STATUSES:
        timeout = request_timeout
        if deadline is not None:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise _AdmissionDeadlineReached(
                    tuple(active[identifier] for identifier in sorted(active))
                )
            timeout = max(1.0, min(request_timeout, remaining))
        endpoint = (
            f"repos/{repository}/actions/workflows/{workflow}/runs"
            f"?status={status}&per_page=100"
        )
        command = ["gh", "api", "--paginate", "--slurp", endpoint]
        try:
            completed = run(
                command,
                check=True,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise AdmissionError("gh CLI is not installed") from exc
        except subprocess.TimeoutExpired as exc:
            raise AdmissionError(
                f"gh api timed out for {status} runs after {timeout:g}s"
            ) from exc
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or "").strip()
            raise AdmissionError(
                f"gh api failed for {status} runs: {detail or exc}"
            ) from exc
        except OSError as exc:
            raise AdmissionError(f"could not run gh api: {exc}") from exc

        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()
            raise AdmissionError(
                f"gh api failed for {status} runs: {detail or completed.returncode}"
            )

        try:
            payload = json.loads(completed.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise AdmissionError(f"gh api returned invalid JSON: {exc}") from exc

        for record in _run_records(payload):
            identifier = record.get("id")
            run_status = record.get("status")
            if not isinstance(identifier, int) or run_status not in ACTIVE_STATUSES:
                continue
            active[identifier] = ActiveRun(
                id=identifier,
                status=run_status,
                event=record.get("event") if isinstance(record.get("event"), str) else None,
                branch=(
                    record.get("head_branch")
                    if isinstance(record.get("head_branch"), str)
                    else None
                ),
            )
    return tuple(active[identifier] for identifier in sorted(active))


def wait_for_admission(
    repository: str,
    *,
    max_wait_seconds: float = MAX_WAIT_SECONDS,
    poll_interval_seconds: float = POLL_INTERVAL_SECONDS,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
    log: Callable[[str], None] | None = None,
    request_timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> AdmissionResult:
    """Wait for active CI runs, but admit Nightly when the bounded cap expires."""
    if max_wait_seconds < 0:
        raise ValueError("max_wait_seconds must not be negative")
    if poll_interval_seconds <= 0:
        raise ValueError("poll_interval_seconds must be positive")
    if request_timeout <= 0:
        raise ValueError("request_timeout must be positive")
    sleep = time.sleep if sleep is None else sleep
    monotonic = time.monotonic if monotonic is None else monotonic
    log = print if log is None else log

    start = monotonic()
    deadline = start + max_wait_seconds
    previous_active: tuple[ActiveRun, ...] = ()

    while True:
        try:
            active = active_ci_runs(
                repository,
                run=run,
                request_timeout=request_timeout,
                deadline=deadline,
                monotonic=monotonic,
            )
        except _AdmissionDeadlineReached as exc:
            now = monotonic()
            elapsed = int(max(0.0, now - start))
            active = exc.active_runs or previous_active
            if active:
                described = ", ".join(entry.describe() for entry in active)
                log(
                    f"::warning::macOS admission bounded wait expired after {elapsed}s "
                    f"with active CI runs: {described}; proceeding."
                )
            else:
                log(
                    f"::warning::macOS admission bounded wait expired after {elapsed}s "
                    "before another API query could start; proceeding."
                )
            return AdmissionResult(True, elapsed, active, None, True)
        except AdmissionError as exc:
            elapsed = int(max(0.0, monotonic() - start))
            log(
                f"::warning::macOS admission API check failed: {exc}; "
                "proceeding without blocking Nightly."
            )
            return AdmissionResult(True, elapsed, previous_active, str(exc), False)

        now = monotonic()
        elapsed = int(max(0.0, now - start))
        if not active:
            if elapsed == 0:
                log("::notice::macOS admission granted immediately; no active CI runs.")
            else:
                log(
                    f"::notice::macOS admission granted after deferring {elapsed}s; "
                    "no active CI runs."
                )
            return AdmissionResult(True, elapsed, (), None, False)

        previous_active = active
        described = ", ".join(entry.describe() for entry in active)
        log(f"::notice::Active CI runs blocking macOS admission: {described}")
        if now >= deadline:
            log(
                f"::warning::macOS admission bounded wait expired after {elapsed}s "
                f"with active CI runs: {described}; proceeding."
            )
            return AdmissionResult(True, elapsed, active, None, True)

        sleep(min(poll_interval_seconds, deadline - now))


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repository",
        default=os.environ.get("GITHUB_REPOSITORY"),
        help="GitHub repository in owner/name form (defaults to GITHUB_REPOSITORY)",
    )
    parser.add_argument(
        "--max-wait-seconds",
        type=float,
        default=float(os.environ.get("MAX_WAIT_SECONDS", MAX_WAIT_SECONDS)),
        help="bounded deferral cap in seconds",
    )
    parser.add_argument(
        "--poll-interval-seconds",
        type=float,
        default=float(os.environ.get("POLL_INTERVAL_SECONDS", POLL_INTERVAL_SECONDS)),
        help="seconds to sleep between active-run queries",
    )
    return parser.parse_args(argv)


def main(
    argv: Sequence[str] | None = None,
    *,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
    log: Callable[[str], None] | None = None,
) -> int:
    run = subprocess.run if run is None else run
    sleep = time.sleep if sleep is None else sleep
    monotonic = time.monotonic if monotonic is None else monotonic
    log = print if log is None else log
    args = parse_args(argv)
    if not args.repository:
        log(
            "::warning::macOS admission skipped because GITHUB_REPOSITORY is not set; "
            "proceeding without blocking Nightly."
        )
        return 0
    if args.max_wait_seconds < 0 or args.poll_interval_seconds <= 0:
        log(
            "::warning::macOS admission has invalid timing configuration; "
            "proceeding without blocking Nightly."
        )
        return 0

    wait_for_admission(
        args.repository,
        max_wait_seconds=args.max_wait_seconds,
        poll_interval_seconds=args.poll_interval_seconds,
        run=run,
        sleep=sleep,
        monotonic=monotonic,
        log=log,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
