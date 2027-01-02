"""Opt-in diagnostic for a disposable PostgreSQL Compose pilot, outside the clock."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from select import select
from subprocess import PIPE, Popen, TimeoutExpired
from threading import Event
from time import perf_counter

from app.loadtest.paced import percentiles

# Only aggregate counts leave PostgreSQL. Resolve direct blockers (including
# queue predecessors) only for lock waiters. A lock can clear between the
# activity snapshot and pg_blocking_pids, so unmatched waits are expected.
# Measure idle age from the last state change at statement start, excluding
# observer work. This measures a gap between calls, not time holding a lock.
QUERY = b"""WITH runtime AS MATERIALIZED (
 SELECT pid, state, state_change, wait_event_type, wait_event,
        wait_event IN ('WALWrite','WALSync') AS wal,
        state='active' AND query ~* '^[[:space:]]*(COMMIT|END)([[:space:]]+(WORK|TRANSACTION))?[[:space:]]*;?[[:space:]]*$' AS committing
 FROM pg_stat_activity WHERE usename='sentinel_runtime'
), direct AS MATERIALIZED (
 SELECT DISTINCT unnest(pg_blocking_pids(pid)) AS pid
 FROM runtime WHERE state='active' AND wait_event_type='Lock'
), blockers AS (
 SELECT count(*) AS seen, count(*) FILTER (WHERE committing) AS committing,
        count(*) FILTER (WHERE state='active' AND wal) AS wal,
        count(*) FILTER (WHERE committing AND wal) AS commit_wal,
        count(*) FILTER (WHERE state='idle in transaction') AS idle_tx,
        count(*) FILTER (WHERE state='idle in transaction'
                         AND state_change <= statement_timestamp() - interval '5 milliseconds') AS idle_tx_5ms,
        count(*) FILTER (WHERE state='active') AS active
 FROM runtime JOIN direct USING (pid)
)
SELECT count(*), count(*) FILTER (WHERE wal),
 count(*) FILTER (WHERE wait_event_type='Lock'),
 count(*) FILTER (WHERE wait_event_type='LWLock' AND NOT wal),
 count(*) FILTER (WHERE wait_event IS NULL),
 count(*) FILTER (WHERE wait_event_type='Lock' AND wait_event='advisory'),
 count(*) FILTER (WHERE wait_event_type='Lock' AND wait_event='transactionid'),
 count(*) FILTER (WHERE wait_event_type='Lock' AND wait_event='tuple'),
 count(*) FILTER (WHERE wait_event_type='Lock' AND wait_event NOT IN ('advisory','transactionid','tuple')),
 (SELECT seen FROM blockers), (SELECT committing FROM blockers),
 (SELECT wal FROM blockers), (SELECT commit_wal FROM blockers),
 (SELECT idle_tx FROM blockers), (SELECT idle_tx_5ms FROM blockers),
 (SELECT active FROM blockers)
 FROM runtime WHERE state='active';\n"""
FIELDS = (
    "active",
    "wal",
    "lock",
    "other_lwlock",
    "no_wait_event",
    "lock_advisory",
    "lock_transactionid",
    "lock_tuple",
    "lock_other",
    "blocker_seen",
    "blocker_commit",
    "blocker_wal",
    "blocker_commit_wal",
    "blocker_idle_tx",
    "blocker_idle_tx_5ms",
    "blocker_active",
)


def _collect(proc, stop, samples):
    due = perf_counter()
    while not stop.wait(max(0, due - perf_counter())):
        sent = perf_counter()
        proc.stdin.write(QUERY)
        proc.stdin.flush()
        if not select([proc.stdout], [], [], 5)[0]:
            raise TimeoutError("PostgreSQL wait observer timed out")
        line = proc.stdout.readline()
        end = perf_counter()
        counts = tuple(map(int, line.strip().split(b"|")))
        if len(counts) != len(FIELDS):
            raise ValueError("Unexpected wait sample")
        samples.append((sent, end, 1000 * (sent - due), counts))
        # Shift phase against 10 ms arrivals and never queue stale samples.
        due = max(sent + 0.009, end + 0.001)


@contextmanager
def observe(root):
    stop = Event()
    samples = []
    with Popen(
        [
            "docker",
            "compose",
            "exec",
            "-T",
            "postgres",
            "psql",
            "-XqAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "sentinel",
            "-d",
            "sentinel",
        ],
        cwd=root,
        stdin=PIPE,
        stdout=PIPE,
    ) as proc:
        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(_collect, proc, stop, samples)
            try:
                yield samples
            finally:
                stop.set()
                try:
                    task.result()
                finally:
                    proc.stdin.close()
                    try:
                        status = proc.wait(timeout=5)
                    except TimeoutExpired:
                        proc.kill()
                        raise
                    if status != 0:
                        raise RuntimeError("Wait observer failed")


def summarize(samples, start, started, rate):
    # Compare unique intervals preceding missed ticks against adjacent clean
    # intervals. Use whole round trips only. Avoid inventing a DB timestamp.
    span = 8 / rate
    misses = [i for i, ok in enumerate(started) if not ok]

    def windows(ticks):
        return {j for i in ticks for j in range(max(0, i - 8), i)}

    before = windows(misses)
    clean = set()
    for i in misses:
        for shift in (-16, 16, -32, 32):
            end = i + shift
            if (
                8 <= end <= len(started)
                and all(started[end - 8 : end])
                and not windows([end]) & before
            ):
                clean.update(windows([end]))
                break

    def group(indices):
        counts = Counter()
        delays = []
        trips = []
        for sent, end, lag, values in samples:
            if sent < start or end >= start + len(started) / rate:
                continue
            if indices is not None and not all(
                j in indices
                for j in range(
                    int((sent - start) * rate), int((end - start) * rate) + 1
                )
            ):
                continue
            counts.update(k for k, n in zip(FIELDS, values, strict=True) if n)
            delays.append(lag)
            trips.append(1000 * (end - sent))
        return dict(
            samples=len(delays),
            with_activity={k: counts[k] for k in FIELDS},
            observer_wakeup=percentiles(delays),
            round_trip=percentiles(trips),
        )

    return dict(
        window_ms=round(span * 1000, 3),
        drops=len(misses),
        all=group(None),
        before_drop=group(before),
        nearby_clean=group(clean),
    )
