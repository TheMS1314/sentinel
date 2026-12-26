"""Bounded fixed-rate measurements for synthetic local acceptance workloads."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from math import ceil
from threading import BoundedSemaphore
from time import perf_counter, sleep


def percentiles(values):
    ordered = sorted(values)
    return {
        f"p{p}_ms": round(ordered[ceil(len(ordered) * p / 100) - 1], 3)
        if ordered
        else None
        for p in (50, 95, 99)
    }


def summarize(samples, offered, seconds, elapsed):
    outcomes = Counter(row[0] for row in samples)
    valid = [row for row in samples if row[0] in ("APPROVE", "HOLD", "BLOCK")]
    durations = [row[1] for row in valid]
    skipped = offered - len(samples)
    errors = len(samples) - len(valid)
    return dict(
        scheduled=offered,
        started=len(samples),
        dropped=skipped,
        failed=errors,
        decisions=len(valid),
        outcomes=dict(outcomes),
        elapsed_s=round(elapsed, 3),
        decisions_per_second=round(len(valid) / max(seconds, elapsed), 2),
        scheduled_latency=percentiles(durations),
        service_latency=percentiles([row[2] for row in valid]),
        start_lag=percentiles([row[1] - row[2] for row in samples]),
        complete=not skipped and not errors,
        meets_target=bool(durations)
        and not skipped
        and not errors
        and sorted(durations)[ceil(len(durations) * 0.95) - 1] < 250,
    )


def measure(submit, *, rate, seconds, workers=8):
    """The caller supplies an isolated operation. No retries or unbounded backlog."""
    if (
        any(
            type(v) is not int or not 1 <= v <= cap
            for v, cap in ((rate, 100), (seconds, 1800), (workers, 32))
        )
        or rate * seconds > 36000
    ):
        raise ValueError("Invalid load profile")
    slots = BoundedSemaphore(workers)
    futures = []

    def invoke(i, due):
        try:
            started = perf_counter()
            try:
                outcome = submit(i)
                if outcome not in (
                    "APPROVE",
                    "HOLD",
                    "BLOCK",
                    "throttled",
                    "unavailable",
                    "lock_timeout",
                    "pool_timeout",
                ):
                    outcome = "invalid"
            except Exception:
                outcome = "error"
            end = perf_counter()
            return outcome, (end - due) * 1000, (end - started) * 1000
        finally:
            slots.release()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        start = perf_counter()
        for i in range(rate * seconds):
            due = start + i / rate
            wait = due - perf_counter()
            if wait > 0:
                sleep(wait)
            # Never generate a catch-up burst after the driver stalls.
            if perf_counter() - due >= 1 / rate or not slots.acquire(blocking=False):
                continue
            futures.append(pool.submit(invoke, i, due))
        samples = [f.result() for f in futures]
        remaining = start + seconds - perf_counter()
        if remaining > 0:
            sleep(remaining)
        elapsed = perf_counter() - start
    return dict(
        rate=rate,
        seconds=seconds,
        workers=workers,
        **summarize(samples, rate * seconds, seconds, elapsed),
    )
