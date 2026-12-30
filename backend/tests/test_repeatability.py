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


def test_cannot_mix_server_limit_settings():
    data = [pilot() for _ in range(4)]
    for trial in data:
        trial["replica_affinity"]["evaluation_limit"] = 2
    assert not evaluate(data[:2], data[2:])["passed"]
    assert evaluate(data[:2], data[2:], evaluation_limit=2)["passed"]
    data[-1]["replica_affinity"]["evaluation_limit"] = 0
    assert not evaluate(data[:2], data[2:], evaluation_limit=2)["passed"]
