"""Join pilot responses to server logs after the timed stages, in memory only."""

from collections import Counter, defaultdict
import json
from math import isfinite

from app.loadtest.paced import percentiles


PHASES = (
    "authorization",
    "agent_lock",
    "agent_held",
    "evaluation_totals",
    "attempt_history",
    "risk_score",
    "authorization_commit",
    "dispatch",
    "claim",
    "guard_lock",
    "claim_lock",
    "claim_commit",
    "gateway",
    "record_result",
    "result_commit",
)


def summarize_responses(responses, lines, *, affected=None):
    """Report paired durations only for unambiguous, successful evaluations."""
    counts = Counter(trace for _, trace, _, _ in responses)
    matched = {}
    for line in lines:
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict):
            continue
        trace = row.get("request_id")
        if not isinstance(trace, str) or not trace or counts[trace] != 1:
            continue
        if row.get("method") != "POST" or row.get("path") != "/transactions/evaluate":
            continue
        if trace in matched:
            matched[trace] = None
            continue
        replica, ms = row.get("instance_id"), row.get("duration_ms")
        matched[trace] = None
        if (
            row.get("status_code") == 200
            and replica in ("backend1", "backend2")
            and type(ms) in (float, int)
            and 0 <= ms <= 1e9
            and isfinite(ms)
        ):
            matched[trace] = (replica, ms, row.get("payment_ms"))

    stages = _aggregate(responses, matched)
    if affected is not None:
        subset = _aggregate(affected, matched)
        for label, stage in stages.items():
            stage["during_saturation"] = subset.get(
                label, dict(responses=0, paired=0, replicas={})
            )
    return stages


def _aggregate(responses, matched):
    stages = {}
    groups = defaultdict(list)
    phases = defaultdict(lambda: defaultdict(list))
    for stage, trace, elapsed, outcome in responses:
        summary = stages.setdefault(stage, dict(responses=0, paired=0, replicas={}))
        summary["responses"] += 1
        match = matched.get(trace)
        if not match or outcome not in ("APPROVE", "BLOCK"):
            continue
        replica, server, timers = match
        if isinstance(timers, dict):
            for name in PHASES:
                value = timers.get(name)
                if type(value) in (int, float) and 0 <= value <= server + 0.001:
                    phases[stage, replica, outcome][name].append(value)
        summary["paired"] += 1
        groups[stage, replica, outcome].append((server, elapsed - server))

    for (stage, replica, outcome), pairs in sorted(groups.items()):
        server, remainder = zip(*pairs)
        by_replica = stages[stage]["replicas"].setdefault(replica, {})
        by_replica[outcome] = dict(
            count=len(pairs),
            server_to_headers=percentiles(server),
            outside_server_timer=percentiles(remainder),
        )
        if timers := phases.get((stage, replica, outcome)):
            by_replica[outcome]["payment_ms"] = {
                name: dict(count=len(values), **percentiles(values))
                for name, values in timers.items()
            }
    return stages
