from uuid import uuid4

import pytest
from app.loadtest.repeatability import evaluate, inspect_trial


def pilot():
    db = dict(
        runtime_connections=20,
        shared_buffers="256MB",
        wal_buffers="32MB",
        wal_compression="lz4",
        fsync="on",
        full_page_writes="on",
        synchronous_commit="on",
    )
    stages = {}
    for name, rate, seconds in [("steady", 20, 1800), ("burst", 100, 60)]:
        n = rate * seconds
        stages[name] = dict(
            rate=rate,
            seconds=seconds,
            workers=8,
            scheduled=n,
            started=n,
            decisions=n,
            failed=0,
            dropped=0,
            dropped_late=0,
            dropped_saturated=0,
            saturation=dict(events=0),
            first_drop=None,
            complete=True,
            isolated_clock=True,
            warmed_pool=True,
            meets_target=True,
            scheduled_latency=dict(p95_ms=30),
            elapsed_s=seconds,
            outcomes=dict(APPROVE=n * 4 // 5, BLOCK=n // 5),
        )
    return dict(
        run_id=uuid4().hex,
        profile="pilot",
        gateway="mock",
        agents=4,
        status="passed",
        reconciled_requests=42008,
        mock_orders=33608,
        redis_rejections=4,
        recovered_orders=4,
        replays=8,
        stages=stages,
        client=dict(keepalive=True, reused=40000),
        clock_cpus=[1, 3],
        replica_affinity=dict(
            pinned=True, allowed_cpus=dict(backend1=[0], backend2=[2])
        ),
        database=dict(before=db, after=db),
    )


def test_repeats_must_be_distinct_and_all_pass():
    a, b, c, d = [pilot() for _ in range(4)]
    assert evaluate([a, b], [c, d])["passed"]
    assert not evaluate([a], [b, c, d])["passed"]
    assert not evaluate([a, b], [a, d])["passed"]
    d["stages"]["burst"]["dropped_saturated"] = 1
    assert not evaluate([a, b], [c, d, pilot(), pilot()])["passed"]


@pytest.mark.parametrize(
    "change",
    [
        lambda r: r.update(replays=7),
        lambda r: r["database"]["after"].update(fsync="off"),
        lambda r: r["stages"]["steady"].update(workers=16),
        lambda r: r["stages"]["burst"].update(dropped_late=1),
        lambda r: r["stages"]["burst"]["scheduled_latency"].update(p95_ms=250),
        lambda r: r["stages"].pop("burst"),
        lambda r: r.update(mock_orders=0),
        lambda r: r.update(clock_cpus=[1, 1]),
    ],
)
def test_no_self_reported_pass_overrides_bad_evidence(change):
    data = pilot()
    change(data)
    assert inspect_trial(data)


def test_capacity_series_cannot_pass_as_eight_slot_baseline():
    data = [pilot() for _ in range(4)]
    for trial in data:
        for stage in trial["stages"].values():
            stage.update(workers=24)
            stage["saturation"].update(peak_reserved=11, admissions_above_eight=7)
    assert not evaluate(data[:2], data[2:])["passed"]
    assert evaluate(data[:2], data[2:], slots=24)["passed"]
    data[0]["stages"]["steady"]["saturation"]["peak_reserved"] = 7
    assert not evaluate(data[:2], data[2:], slots=24)["passed"]


def test_socket_x86_gate_rejects_mixed_transport_architecture_and_extra_slots():
    trials = [pilot() for _ in range(4)]
    for r in trials:
        r["architecture"] = "x86_64"
        for db in r["database"].values():
            db.update(socket_connections=20, local_scram=True)
        for stage in r["stages"].values():
            stage["saturation"].update(peak_reserved=8, admissions_above_eight=0)

    def passed():
        return evaluate(trials[:2], trials[2:], socket=True, x86=True)["passed"]

    assert passed()
    assert not evaluate(trials[:2], trials[2:])["passed"]
    r = trials[-1]
    r["architecture"] = "aarch64"
    assert not passed()
    r["architecture"] = "x86_64"
    r["database"]["after"]["socket_connections"] = 19
    assert not passed()
    r["database"]["after"]["socket_connections"] = 20
    r["stages"]["burst"]["saturation"]["peak_reserved"] = 9
    assert not passed()


def test_sync_write_profile_requires_evidence_from_both_snapshots():
    trials = [pilot() for _ in range(4)]
    for trial in trials:
        for db in trial["database"].values():
            db.update(wal_sync_method="open_datasync", track_wal_io_timing="on")
    assert evaluate(trials[:2], trials[2:], sync_writes=True)["passed"]
    assert not evaluate(trials[:2], trials[2:])["passed"]
    trials[-1]["database"]["after"] = dict(
        trials[-1]["database"]["after"], wal_sync_method="fdatasync"
    )
    assert not evaluate(trials[:2], trials[2:], sync_writes=True)["passed"]


def test_large_wal_segments_must_match_across_hosts_and_snapshots():
    trials = [pilot() for _ in range(4)]
    for trial in trials:
        for db in trial["database"].values():
            db["wal_segment_size"] = "512MB"
    assert evaluate(trials[:2], trials[2:], preallocate_wal=True)["passed"]
    assert not evaluate(trials[:2], trials[2:])["passed"]
    del trials[0]["database"]["before"]["wal_segment_size"]
    assert not evaluate(trials[:2], trials[2:], preallocate_wal=True)["passed"]


def test_normal_intervals_must_be_observed_on_both_replicas():
    trials = [pilot() for _ in range(4)]
    for trial in trials:
        trial["background_intervals"] = {"backend1": [30, 15], "backend2": [30, 15]}
    assert evaluate(trials[:2], trials[2:], normal_intervals=True)["passed"]
    assert not evaluate(trials[:2], trials[2:])["passed"]
    trials[-1]["background_intervals"]["backend2"] = [1, 1]
    assert not evaluate(trials[:2], trials[2:], normal_intervals=True)["passed"]
    del trials[-1]["background_intervals"]
    assert not evaluate(trials[:2], trials[2:], normal_intervals=True)["passed"]


def test_distinct_core_gate_checks_siblings_and_timer_overlap():
    trials = [pilot() for _ in range(4)]
    for trial in trials:
        trial["replica_affinity"].update(
            topology={"0": [0, 0], "1": [0, 1], "2": [0, 0], "3": [0, 1]},
            allowed_cpus={"backend1": [0], "backend2": [1]},
        )
        trial["clock_cpus"] = [3, 2]
    assert evaluate(trials[:2], trials[2:], distinct_cores=True)["passed"]
    assert not evaluate(trials[:2], trials[2:])["passed"]
    trials[0]["clock_cpus"] = [3, 1]
    assert not evaluate(trials[:2], trials[2:], distinct_cores=True)["passed"]
    trials[0]["clock_cpus"] = [3, 2]
    trials[0]["replica_affinity"]["topology"]["1"] = [0, 0]
    assert not evaluate(trials[:2], trials[2:], distinct_cores=True)["passed"]


def test_prepared_client_profile_cannot_mix_with_baseline():
    trials = [pilot() for _ in range(4)]
    for trial in trials:
        for db in trial["database"].values():
            db.update(prepared_clients=20, socket_connections=20, local_scram=True)
        for stage in trial["stages"].values():
            stage["saturation"].update(peak_reserved=8, admissions_above_eight=0)
    assert evaluate(trials[:2], trials[2:], prepared=True, socket=True)["passed"]
    assert not evaluate(trials[:2], trials[2:], socket=True)["passed"]
    trials[1]["database"]["before"]["prepared_clients"] = 19
    assert not evaluate(trials[:2], trials[2:], prepared=True, socket=True)["passed"]


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(checkpoint_timeout="5min"),
        lambda d: d.update(checkpoint_flush_after="512kB"),
        lambda d: d.update(checkpoint_completion_target="0.9"),
        lambda d: d["checkpoints"].update(timed=0),
        lambda d: d["checkpoints"].update(buffers=0),
        lambda d: d["checkpoints"].update(stats_reset="new"),
        lambda d: d["checkpoints"].update(sync_ms=-1),
        lambda d: d.pop("checkpoints"),
    ],
)
def test_spread_requires_consistent_settings_and_completed_checkpoint(change):
    trials = [pilot() for _ in range(4)]
    for trial in trials:
        for n, point in enumerate(("before", "after")):
            trial["database"][point] = dict(
                trial["database"][point],
                wal_sync_method="open_datasync",
                track_wal_io_timing="on",
                checkpoint_timeout="12min",
                checkpoint_completion_target="0.95",
                checkpoint_flush_after="128kB",
                checkpoints=dict(
                    timed=n,
                    requested=1,
                    buffers=n * 500,
                    write_ms=100 * n,
                    sync_ms=5 * n,
                    stats_reset="initial",
                ),
            )
    options = dict(sync_writes=True, spread_checkpoints=True)
    assert evaluate(trials[:2], trials[2:], **options)["passed"]
    assert not evaluate(trials[:2], trials[2:], sync_writes=True)["passed"]
    change(trials[-1]["database"]["after"])
    assert not evaluate(trials[:2], trials[2:], **options)["passed"]


def test_sampling_and_clock_cpu_cannot_mask_a_capacity_miss():
    data = pilot()
    data["stages"]["burst"]["wait_trace"] = {}
    assert "burst diagnostic sampling" in inspect_trial(data)
    del data["stages"]["burst"]["wait_trace"]
    data["replica_affinity"].update(
        topology={str(i): [0, i] for i in range(4)}, driver_cpus=[0, 2, 3]
    )
    assert not inspect_trial(data, distinct_cores=True)
    data["replica_affinity"]["driver_cpus"].append(1)
    assert "driver placement" in inspect_trial(data, distinct_cores=True)
