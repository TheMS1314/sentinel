"""Offline gate for full, pinned HTTP pilot reports. Environment labels are user supplied."""

import argparse
import json
from pathlib import Path
from uuid import UUID

from app.loadtest.http_authorization import PROFILES, meets_target


def inspect_trial(data, *, slots=8, evaluation_limit=0):
    """Return all failed criteria. Check the evidence independently of reported status."""
    errors = []

    def check(ok, name):
        if not ok:
            errors.append(name)

    try:
        check(UUID(data["run_id"], version=4).hex == data["run_id"], "run ID")
        check(
            data["profile"] == "pilot"
            and data["gateway"] == "mock"
            and data["agents"] == 4,
            "workload",
        )
        check(
            data["client"]["keepalive"] is True and data["client"]["reused"] > 0,
            "transport",
        )
        affinity = data["replica_affinity"]
        check(
            affinity["pinned"] is True
            and affinity["allowed_cpus"] == {"backend1": [0], "backend2": [2]},
            "placement",
        )
        check(
            affinity.get("evaluation_limit", 0) == evaluation_limit,
            "evaluation concurrency",
        )
        cpus = data["clock_cpus"]
        check(
            len(cpus) == len(set(cpus)) == 2
            and all(type(c) is int and c >= 0 for c in cpus),
            "paired clock",
        )
        for point in ("before", "after"):
            db = data["database"][point]
            check(
                all(
                    db[k] == "on"
                    for k in ("fsync", "synchronous_commit", "full_page_writes")
                ),
                point + " durability",
            )
            check(
                db["runtime_connections"] == 20
                and db["shared_buffers"] == "256MB"
                and db["wal_buffers"] == "32MB"
                and db["wal_compression"] == "lz4",
                point + " database profile",
            )
        for label, rate, seconds in PROFILES["pilot"]:
            stage = data["stages"][label]
            count = rate * seconds
            if slots == 24:
                peak = stage["saturation"]["peak_reserved"]
                above = stage["saturation"]["admissions_above_eight"]
                check(
                    1 <= peak <= slots
                    and 0 <= above <= count
                    and ((peak > 8) == (above > 0)),
                    label + " occupancy",
                )
            check(
                (stage["rate"], stage["seconds"], stage["workers"])
                == (rate, seconds, slots)
                and stage["isolated_clock"] is True
                and stage["warmed_pool"] is True,
                label + " profile",
            )
            check(
                stage["scheduled"] == stage["started"] == stage["decisions"] == count
                and stage["outcomes"]
                == {"APPROVE": count * 4 // 5, "BLOCK": count // 5},
                label + " decisions",
            )
            check(
                stage["dropped"]
                == stage["dropped_late"]
                == stage["dropped_saturated"]
                == stage["failed"]
                == stage["saturation"]["events"]
                == 0
                and stage["first_drop"] is None
                and stage["complete"] is True,
                label + " admission",
            )
            check(
                0 <= stage["scheduled_latency"]["p95_ms"] < 250
                and stage["elapsed_s"] >= seconds,
                label + " timing",
            )
        check(data["status"] == "passed" and meets_target(data), "target or recovery")
    except (KeyError, TypeError, ValueError, AttributeError):
        errors.append("malformed or incomplete report")
    return errors


def evaluate(local, hosted, *, slots=8, evaluation_limit=0):
    if slots not in (8, 24):
        raise ValueError("Unsupported slot limit")
    seen = set()
    results = []
    for host, trials in (("local", local), ("hosted", hosted)):
        for data in trials:
            errors = inspect_trial(data, slots=slots, evaluation_limit=evaluation_limit)
            rid = data.get("run_id") if isinstance(data, dict) else None
            if isinstance(rid, str):
                if rid in seen:
                    errors.append("duplicate run ID")
                seen.add(rid)
            results.append(dict(environment=host, errors=errors))
    sufficient = min(len(local), len(hosted)) >= 2
    return dict(
        client_slots=slots,
        evaluation_limit=evaluation_limit,
        passed=sufficient and all(not r["errors"] for r in results),
        sufficient_trials=sufficient,
        trials=results,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evaluation-limit", type=int, choices=(0, 2), default=0)
    parser.add_argument("--slots", type=int, choices=(8, 24), default=8)
    for group in ("local", "hosted"):
        parser.add_argument("--" + group, type=Path, nargs="+", required=True)
    args = parser.parse_args()
    try:
        report = evaluate(
            *(
                [json.loads(p.read_text()) for p in files]
                for files in (args.local, args.hosted)
            ),
            slots=args.slots,
            evaluation_limit=args.evaluation_limit,
        )
    except (OSError, ValueError):
        parser.error("Could not read a pilot JSON report")
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
