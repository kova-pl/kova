"""Open-loop capacity primitives. Missing evidence never establishes capacity."""
from __future__ import annotations

import math
import queue
import threading
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Arrival:
    scheduled_ns: int
    dispatched_ns: int
    completed_ns: int | None
    success: bool


def scheduled_arrivals(start_ns: int, rate: float, count: int):
    if rate <= 0 or not math.isfinite(rate) or count < 0:
        raise ValueError("positive finite rate and nonnegative count required")
    return [start_ns + int(i * 1_000_000_000 / rate) for i in range(count)]


def generator_valid(arrivals, max_lag_ns):
    if max_lag_ns < 0:
        raise ValueError("negative lag threshold")
    return bool(arrivals) and all(0 <= a.dispatched_ns - a.scheduled_ns <= max_lag_ns for a in arrivals)


def run_open_loop(operation, rate, count, concurrency, max_lag_ns):
    """Submit independently of completion; full queue is an explicit rejection.

    operation() must return truthy on success. Exceptions count as failures.
    Workers are drained before returning, retaining all arrivals.
    """
    if concurrency < 1:
        raise ValueError("concurrency must be positive")
    pending = queue.Queue(maxsize=concurrency)
    results = [None] * count

    def worker():
        while True:
            item = pending.get()
            try:
                if item is None:
                    return
                i, scheduled, dispatched = item
                try:
                    success = bool(operation())
                except Exception:
                    success = False
                results[i] = Arrival(scheduled, dispatched, time.monotonic_ns(), success)
            finally:
                pending.task_done()

    offsets = scheduled_arrivals(0, rate, count)
    threads = []
    try:
        for _ in range(concurrency):
            thread = threading.Thread(target=worker)
            thread.start()
            threads.append(thread)
        start = time.monotonic_ns()
        for i, offset in enumerate(offsets):
            scheduled = start + offset
            delay = scheduled - time.monotonic_ns()
            if delay > 0:
                time.sleep(delay / 1e9)
            dispatched = time.monotonic_ns()
            try:
                pending.put_nowait((i, scheduled, dispatched))
            except queue.Full:
                results[i] = Arrival(scheduled, dispatched, None, False)
    finally:
        for _ in threads:
            pending.put(None)
        pending.join()
        for thread in threads:
            thread.join()
    return results, generator_valid(results, max_lag_ns)


def percentile(values, p):
    if not values:
        return None
    values = sorted(values)
    return values[max(0, math.ceil(p * len(values)) - 1)]


def summarize(arrivals, duration_seconds, deadline_ns, max_lag_ns):
    if (not math.isfinite(duration_seconds) or duration_seconds <= 0
            or not isinstance(deadline_ns, int) or isinstance(deadline_ns, bool) or deadline_ns <= 0
            or not isinstance(max_lag_ns, int) or isinstance(max_lag_ns, bool) or max_lag_ns < 0):
        raise ValueError("positive duration and deadline and nonnegative lag required")
    window_ns = round(duration_seconds * 1_000_000_000)
    if window_ns <= 0:
        raise ValueError("measurement window must be at least one nanosecond")
    latencies = [a.completed_ns - a.scheduled_ns for a in arrivals if a.success and a.completed_ns is not None]
    return {
        "window_ns": window_ns,
        "max_lag_ns": max_lag_ns,
        "deadline_ns": deadline_ns,
        "arrivals": len(arrivals),
        "rejected_or_failed": len(arrivals) - len(latencies),
        "on_time_per_second": sum(v <= deadline_ns for v in latencies) / duration_seconds,
        "latency_ns": {str(p): percentile(latencies, p) for p in (0.5, 0.95, 0.99, 0.999)},
    }


def debt_deltas(cycles, dimensions):
    """Debt stocks at consecutive complete reclaim-cycle boundaries after warm-up."""
    if len(cycles) < 3 or not dimensions:
        return None
    if any(set(c) != set(dimensions) for c in cycles):
        return None
    if any(not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) or v < 0 for c in cycles for v in c.values()):
        return None
    return {d: cycles[-1][d] - cycles[0][d] for d in dimensions}


def sustainable(summary, generator_ok, cycles, dimensions, sla):
    debt = debt_deltas(cycles, dimensions)
    p = summary['latency_ns']
    return bool(generator_ok and debt is not None and all(v <= 0 for v in debt.values())
                and summary['rejected_or_failed'] == 0
                and summary['on_time_per_second'] >= sla['throughput']
                and p['0.99'] is not None and p['0.99'] <= sla['p99_ns']
                and p['0.999'] is not None and p['0.999'] <= sla['p999_ns'])
