"""Bounded fixed-rate measurements for synthetic local acceptance workloads."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from math import ceil
import gc
import os
from multiprocessing import get_context
from threading import Barrier, BoundedSemaphore, Lock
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
        mean_busy_workers=round(
            sum(row[2] for row in samples) / (max(seconds, elapsed) * 1000), 3
        ),
        service_latency=percentiles([row[2] for row in valid]),
        start_lag=percentiles([row[1] - row[2] for row in samples]),
        complete=not skipped and not errors,
        meets_target=bool(durations)
        and not skipped
        and not errors
        and sorted(durations)[ceil(len(durations) * 0.95) - 1] < 250,
    )


class SlotTrace:
    """Observe the same nonblocking semaphore under a lock shared with releases."""

    def __init__(self):
        self.lock = Lock()
        self.held = {}
        self.states = None
        self.affected = set()
        self.queued = 0
        self.events = 0
        self.peak_reserved = self.above_eight = 0
        self.longest = self.run = 0
        self.last = None
        self.oldest_ms = []

    def share(self, count):
        # One byte per arrival (at most 36,000). Only the clock owns held
        # and the drop statistics. Workers update the shared lifecycle.
        ctx = get_context("spawn")
        self.lock = ctx.Lock()
        self.states = ctx.RawArray("B", count)

    def reserve(self, slots, index):
        with self.lock:
            if self.states is not None:
                # At most one entry per slot, including finished workers
                # awaiting reclamation at this tick. No manager RPCs.
                self.held = {
                    i: (start, self.states[i] == 2)
                    for i, (start, _) in self.held.items()
                    if self.states[i]
                }
            now = perf_counter()
            if slots.acquire(False):
                if self.states is not None:
                    self.states[index] = 1
                self.held[index] = (now, False)
                occupied = len(self.held)
                self.peak_reserved = max(self.peak_reserved, occupied)
                self.above_eight += int(occupied > 8)
                return True
            self.events += 1
            self.run = self.run + 1 if self.last == index - 1 else 1
            self.longest = max(self.longest, self.run)
            self.last = index
            self.affected.update(self.held)
            self.queued += sum(not running for _, running in self.held.values())
            self.oldest_ms.append(1000 * (now - min(t for t, _ in self.held.values())))
            return False

    def begin(self, index):
        with self.lock:
            if self.states is not None:
                self.states[index] = 2
            else:
                self.held[index] = (self.held[index][0], True)

    def release(self, slots, index):
        with self.lock:
            if self.states is not None:
                self.states[index] = 0
            else:
                del self.held[index]
            slots.release()

    def summary(self):
        return dict(
            events=self.events,
            peak_reserved=self.peak_reserved,
            admissions_above_eight=self.above_eight,
            unique_requests=len(self.affected),
            queued_observations=self.queued,
            longest_run=self.longest,
            oldest_slot_age=percentiles(self.oldest_ms),
        )


class _Schedule:
    """One ordered stream. Only the first wakeup for a tick can reserve a slot."""

    def __init__(self, rate, seconds, slots, stop_on_drop, trace=None):
        self.trace = trace
        self.rate = rate
        self.count = rate * seconds
        self.slots = slots
        self.stop_on_drop = stop_on_drop
        self.index = self.late = self.saturated = 0
        self.first_drop = None
        self.backup_claims = 0
        self.max_lag = 0.0
        self.start = perf_counter()

    def claim(self, i, due, secondary=False):
        if i != self.index:
            return None
        self.index += 1
        lag = perf_counter() - due
        self.max_lag = max(self.max_lag, lag)
        self.backup_claims += int(secondary)
        if lag >= 1 / self.rate:
            self.late += 1
        elif not (
            self.trace.reserve(self.slots, i)
            if self.trace
            else self.slots.acquire(False)
        ):
            self.saturated += 1
        else:
            return i, due
        if self.first_drop is None:
            self.first_drop = dict(index=i, lag_ms=round(lag * 1000, 3))
            if self.stop_on_drop:
                self.index = self.count
        return None

    def result(self):
        return None, (
            self.start,
            self.late,
            self.saturated,
            self.first_drop,
            self.backup_claims,
            self.max_lag,
            (
                self.trace.affected,
                self.trace.events,
                self.trace.longest,
                self.trace.queued,
                self.trace.oldest_ms,
                self.trace.peak_reserved,
                self.trace.above_eight,
            )
            if self.trace and self.trace.states is not None
            else None,
        )


def _wait_until(due, poll):
    wait = due - perf_counter()
    if wait > poll:
        sleep(wait - poll)
    if poll:
        while perf_counter() < due:
            pass


def _clock(*args, dedicated=False):
    schedule = _Schedule(*args)
    while schedule.index < schedule.count:
        i = schedule.index
        due = schedule.start + i / schedule.rate
        _wait_until(due, 0.0005 if dedicated else 0)
        message = schedule.claim(i, due)
        if message:
            yield message
    yield schedule.result()


def _yield_until(due):
    # Start waking just before the tick. Each yield releases the GIL so a
    # preempted primary does not prevent the backup from acquiring it.
    remaining = due - perf_counter()
    if remaining > 0.00075:
        sleep(remaining - 0.00075)
    while perf_counter() < due:
        sleep(0)


def _paired_clock(sender, cpu, backup, *args):
    # Independent Linux timer wakeups share one admission decision and pipe.
    # The backup sleeps through normal dispatch and never retries a drop.
    # A descheduled Python thread can otherwise retain the GIL across
    # much of a 10 ms tick. This process runs only the two clock threads.
    import sys

    sys.setswitchinterval(0.0005)
    lock = Lock()
    schedule = _Schedule(*args)

    def start():
        schedule.start = perf_counter()

    ready = Barrier(2, action=start, timeout=5)

    def run(core, secondary):
        os.sched_setaffinity(0, {core})
        ready.wait()
        while True:
            with lock:
                i = schedule.index
                if i >= schedule.count:
                    return
            due = schedule.start + i / schedule.rate
            if secondary:
                _wait_until(due + 0.001, 0)
            else:
                _yield_until(due)
            with lock:
                message = schedule.claim(i, due, secondary)
                if message:
                    sender.send(message)

    with ThreadPoolExecutor(max_workers=1) as pool:
        other = pool.submit(run, backup, True)
        run(cpu, False)
        other.result()
    sender.send(schedule.result())


def _send_clock(sender, *args):
    cpu = os.getenv("SENTINEL_LOAD_CLOCK_CPU")
    backup = os.getenv("SENTINEL_LOAD_BACKUP_CPU")
    with sender:
        if backup is not None:
            if cpu is None or int(cpu) == int(backup):
                raise ValueError("Backup clock requires a distinct primary CPU")
            _paired_clock(sender, int(cpu), int(backup), *args)
            return
        if cpu is not None:
            os.sched_setaffinity(0, {int(cpu)})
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


def measure(
    submit,
    *,
    rate,
    seconds,
    workers=8,
    stop_on_drop=False,
    isolated=False,
    warm_connection=None,
    trace=None,
):
    """The caller supplies an isolated operation. No retries or unbounded backlog."""
    if (
        any(
            type(v) is not int or not 1 <= v <= cap
            for v, cap in ((rate, 100), (seconds, 1800), (workers, 32))
        )
        or rate * seconds > 36000
    ):
        raise ValueError("Invalid load profile")
    if trace is not None and isolated:
        trace.share(rate * seconds)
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
            if trace:
                trace.begin(i)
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
            if trace:
                trace.release(slots, i)
            else:
                slots.release()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        if warm_connection is not None:
            # Collect the prebuilt workload outside the measured interval.
            if trace is not None and isolated:
                gc.collect()
            # Hold each connection until every thread is up so LIFO pools
            # cannot keep handing out one connection. No application work.
            ready = Barrier(workers, timeout=10)

            def warm():
                try:
                    with warm_connection():
                        ready.wait()
                except BaseException:
                    ready.abort()
                    raise

            warmups = [pool.submit(warm) for _ in range(workers)]
            for task in warmups:
                task.result()
        clock = _isolated_clock if isolated else _clock
        args = (rate, seconds, slots, stop_on_drop)
        if trace:
            args += (trace,)
        for i, value in clock(*args):
            if i is None:
                start, late, saturated, first_drop, backup_claims, max_lag, snapshot = (
                    value
                )
                if snapshot is not None:
                    (
                        trace.affected,
                        trace.events,
                        trace.longest,
                        trace.queued,
                        trace.oldest_ms,
                        trace.peak_reserved,
                        trace.above_eight,
                    ) = snapshot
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
    if trace and isolated and any(trace.states):
        raise AssertionError("Isolated load clock leaked a worker slot")
    return dict(
        rate=rate,
        seconds=seconds,
        workers=workers,
        isolated_clock=isolated,
        warmed_pool=warm_connection is not None,
        backup_claims=backup_claims,
        max_clock_lag_ms=round(max_lag * 1000, 3),
        dropped_late=late,
        dropped_saturated=saturated,
        first_drop=first_drop,
        **summarize(samples, rate * seconds, seconds, elapsed),
    )
