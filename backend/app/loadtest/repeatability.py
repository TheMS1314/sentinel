"""Offline gate for full, pinned HTTP pilot reports. Environment labels are user supplied."""

import argparse
import json
from pathlib import Path
from uuid import UUID

from app.loadtest.placement import replicas
from app.loadtest.http_authorization import PROFILES, meets_target


def inspect_trial(
    data,
    *,
    slots=8,
    socket=False,
    x86=False,
    sync_writes=False,
    prepared=False,
    distinct_cores=False,
    normal_intervals=False,
    preallocate_wal=False,
    spread_checkpoints=False,
):
    """Return all failed criteria. Check the evidence independently of reported status."""
    errors = []

    def check(ok, name):
        if not ok:
            errors.append(name)

    try:
        cadence = [30, 15] if normal_intervals else [1, 1]
        if normal_intervals or "background_intervals" in data:
            check(
                data.get("background_intervals")
                == {"backend1": cadence, "backend2": cadence},
                "background intervals",
            )
        if x86:
            check(data.get("architecture") == "x86_64", "architecture")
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
        check(("topology" in affinity) == distinct_cores, "core profile")
        first, second = replicas(affinity["topology"]) if distinct_cores else (0, 2)
        if distinct_cores:
            check(
                all(
                    str(cpu) in affinity["topology"] and cpu not in (first, second)
                    for cpu in data["clock_cpus"]
                ),
                "clock placement",
            )
        check(
            affinity["pinned"] is True
            and affinity["allowed_cpus"] == {"backend1": [first], "backend2": [second]},
            "placement",
        )
        cpus = data["clock_cpus"]
        check(
            len(cpus) == len(set(cpus)) == 2
            and all(type(c) is int and c >= 0 for c in cpus),
            "paired clock",
        )
        if "driver_cpus" in affinity:
            check(
                distinct_cores
                and len(cpus) == 2
                and affinity["driver_cpus"]
                == sorted(int(c) for c in affinity["topology"] if int(c) != cpus[0]),
                "driver placement",
            )
        for point in ("before", "after"):
            db = data["database"][point]
            check(
                db.get("prepared_clients", 0) == (20 if prepared else 0),
                point + " prepared clients",
            )
            method = db.get("wal_sync_method", "fdatasync")
            check(
                method == ("open_datasync" if sync_writes else "fdatasync"),
                point + " WAL sync method",
            )
            check(
                db.get("wal_segment_size", "16MB")
                == ("512MB" if preallocate_wal else "16MB"),
                point + " WAL segment size",
            )
            check(
                (
                    sync_writes
                    and db.get("checkpoint_timeout") == "12min"
                    and db.get("checkpoint_completion_target") == "0.95"
                    and db.get("checkpoint_flush_after") == "128kB"
                )
                if spread_checkpoints
                else db.get("checkpoint_timeout", "5min") == "5min",
                point + " checkpoint profile",
            )
            if sync_writes:
                check(db.get("track_wal_io_timing") == "on", point + " WAL I/O timing")
            if socket:
                check(
                    db.get("socket_connections") == 20
                    and db.get("local_scram") is True,
                    point + " SCRAM socket",
                )
            else:
                check(db.get("socket_connections", 0) == 0, point + " TCP transport")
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
        if spread_checkpoints:
            start, end = (
                data["database"][k]["checkpoints"] for k in ("before", "after")
            )
            check(
                bool(start["stats_reset"])
                and start["stats_reset"] == end["stats_reset"]
                and end["timed"] > start["timed"]
                and end["buffers"] > start["buffers"]
                and all(
                    end[k] >= start[k] >= 0
                    for k in ("requested", "sync_ms", "write_ms", "buffers", "timed")
                ),
                "checkpoint activity",
            )
        for label, rate, seconds in PROFILES["pilot"]:
            stage = data["stages"][label]
            check("wait_trace" not in stage, label + " diagnostic sampling")
            count = rate * seconds
            if slots == 24 or socket or x86:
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


def evaluate(
    local,
    hosted,
    *,
    slots=8,
    socket=False,
    x86=False,
    sync_writes=False,
    prepared=False,
    distinct_cores=False,
    normal_intervals=False,
    preallocate_wal=False,
    spread_checkpoints=False,
):
    if slots not in (8, 24):
        raise ValueError("Unsupported slot limit")
    seen = set()
    results = []
    for host, trials in (("local", local), ("hosted", hosted)):
        for data in trials:
            errors = inspect_trial(
                data,
                slots=slots,
                socket=socket,
                x86=x86,
                sync_writes=sync_writes,
                spread_checkpoints=spread_checkpoints,
                preallocate_wal=preallocate_wal,
                normal_intervals=normal_intervals,
                distinct_cores=distinct_cores,
                prepared=prepared,
            )
            rid = data.get("run_id") if isinstance(data, dict) else None
            if isinstance(rid, str):
                if rid in seen:
                    errors.append("duplicate run ID")
                seen.add(rid)
            results.append(dict(environment=host, errors=errors))
    sufficient = min(len(local), len(hosted)) >= 2
    return dict(
        client_slots=slots,
        transport="socket" if socket else "tcp",
        require_x86=x86,
        sync_writes=sync_writes,
        preallocate_wal=preallocate_wal,
        spread_checkpoints=spread_checkpoints,
        normal_intervals=normal_intervals,
        distinct_cores=distinct_cores,
        prepared=prepared,
        passed=sufficient and all(not r["errors"] for r in results),
        sufficient_trials=sufficient,
        trials=results,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--distinct-cores", action="store_true")
    parser.add_argument("--prepared", action="store_true")
    parser.add_argument("--normal-intervals", action="store_true")
    parser.add_argument("--spread-checkpoints", action="store_true")
    parser.add_argument("--preallocate-wal", action="store_true")
    parser.add_argument("--sync-writes", action="store_true")
    parser.add_argument("--socket", action="store_true")
    parser.add_argument("--x86", action="store_true")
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
            prepared=args.prepared,
            distinct_cores=args.distinct_cores,
            normal_intervals=args.normal_intervals,
            socket=args.socket,
            x86=args.x86,
            sync_writes=args.sync_writes,
            preallocate_wal=args.preallocate_wal,
            spread_checkpoints=args.spread_checkpoints,
        )
    except (OSError, ValueError):
        parser.error("Could not read a pilot JSON report")
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
