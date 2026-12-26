"""Bounded fixed-rate measurements for synthetic local acceptance workloads."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from math import ceil
import os
from multiprocessing import get_context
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


def _clock(rate, seconds, slots, stop_on_drop, *, dedicated=False):
    start = perf_counter()
    late = saturated = 0
    first_drop = None
    for i in range(rate * seconds):
        due = start + i / rate
        wait = due - perf_counter()
        # An explicitly dedicated clock can poll during the last 10 ms.
        # Dispatch never precedes the deadline. Late arrivals still count.
        if dedicated:
            if wait > 0.010:
                sleep(wait - 0.010)
            while perf_counter() < due:
                pass
        elif wait > 0:
            sleep(wait)
        lag = perf_counter() - due
        if lag >= 1 / rate:
            late += 1
        elif not slots.acquire(False):
            saturated += 1
        else:
            yield i, due
            continue
        if first_drop is None:
            first_drop = dict(index=i, lag_ms=round(lag * 1000, 3))
            if stop_on_drop:
                break
    yield None, (start, late, saturated, first_drop)


def _send_clock(sender, *args):
    cpu = os.getenv("SENTINEL_LOAD_CLOCK_CPU")
    if cpu is not None:
        os.sched_setaffinity(0, {int(cpu)})
    with sender:
        for message in _clock(*args, dedicated=cpu is not None):
            sender.send(message)


def _isolated_clock(*args):
    # Spawn without inheriting DB sockets. A slot covers IPC, queueing and work.
    ctx = get_context("spawn")
    receiver, sender = ctx.Pipe(duplex=False)
    process = ctx.Process(target=_send_clock, args=(sender, *args), daemon=True)
    with receiver, sender:
        process.start()
        sender.close()
        try:
            while True:
                message = receiver.recv()
                yield message
                if message[0] is None:
                    break
            process.join()
            if process.exitcode:
                raise RuntimeError("Load clock failed")
        finally:
            if process.is_alive():
                process.terminate()
            process.join()
            process.close()


def measure(submit, *, rate, seconds, workers=8, stop_on_drop=False, isolated=False):
    """The caller supplies an isolated operation. No retries or unbounded backlog."""
    if (
        any(
            type(v) is not int or not 1 <= v <= cap
            for v, cap in ((rate, 100), (seconds, 1800), (workers, 32))
        )
        or rate * seconds > 36000
    ):
        raise ValueError("Invalid load profile")
    slots = (
        get_context("spawn").BoundedSemaphore(workers)
        if isolated
        else BoundedSemaphore(workers)
    )
    # Retain compact measurements, not every completed Future and its locks.
    pending = []
    samples = []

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
        clock = _isolated_clock if isolated else _clock
        for i, value in clock(rate, seconds, slots, stop_on_drop):
            if i is None:
                start, late, saturated, first_drop = value
                continue
            pending.append(pool.submit(invoke, i, value))
            if len(pending) >= 2 * workers:
                active = []
                for task in pending:
                    if task.done():
                        samples.append(task.result())
                    else:
                        active.append(task)
                pending = active
        if first_drop and stop_on_drop:
            reason = "late" if late else "saturated"
            raise AssertionError(
                f"Missed arrival {first_drop['index']} at {rate}/s ({reason}, lag {first_drop['lag_ms']:.3f} ms)"
            )
        samples.extend(f.result() for f in pending)
        remaining = start + seconds - perf_counter()
        if remaining > 0:
            sleep(remaining)
        elapsed = perf_counter() - start
    return dict(
        rate=rate,
        seconds=seconds,
        workers=workers,
        isolated_clock=isolated,
        dropped_late=late,
        dropped_saturated=saturated,
        first_drop=first_drop,
        **summarize(samples, rate * seconds, seconds, elapsed),
    )
