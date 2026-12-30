"""The HTTP acceptance report must fail on inconsistent financial evidence."""

import pytest

from app.loadtest.http_authorization import verify


def approval():
    return [
        "a",
        "agent",
        "actor",
        "APPROVE",
        "mock",
        100,
        "mock_order_a",
        100,
        [["pending", "reserved", "available", 100], ["mock", "mock", "reserved", 100]],
    ]


def test_mixed_http_journal():
    blocked = ["b", "agent", "actor", "BLOCK", None, None, None, None, None]
    pending = [
        "c",
        "agent",
        "actor",
        "APPROVE",
        "pending",
        100,
        None,
        None,
        [["pending", "reserved", "available", 100]],
    ]
    rows = [approval(), blocked, pending]
    expected = {r[0]: tuple(r[1:5]) for r in rows}
    verify(rows, expected)
    with pytest.raises(AssertionError):
        verify(rows[:-1], expected)
    with pytest.raises(AssertionError):
        verify([approval(), approval(), pending], expected)
    for row in (blocked, pending):
        row[7] = 100
        with pytest.raises(AssertionError):
            verify(rows, expected)
        row[7] = None


@pytest.mark.parametrize(
    "index,value",
    [
        (0, "wrong"),
        (1, "another"),
        (2, "admin"),
        (3, "BLOCK"),
        (4, "processing"),
        (5, 1),
        (6, "mock_order_b"),
        (7, None),
        (8, approval()[8] * 2),
        (8, approval()[8][::-1]),
        (8, approval()[8][:1]),
    ],
)
def test_mismatched_orders_are_rejected(index, value):
    row = approval()
    row[index] = value
    with pytest.raises(AssertionError):
        verify([row], {"a": ("agent", "actor", "APPROVE", "mock")})


def test_unknown_profile_has_no_side_effects():
    from app.loadtest.http_authorization import run

    with pytest.raises(KeyError):
        run(None, None, None, {}, None, profile="unknown")


@pytest.mark.parametrize("drop", [False, True])
def test_pilot_schedule_and_recovery_without_wall_clock(monkeypatch, drop):
    """Exercise admission bookkeeping with a fake clock and synthetic evidence."""
    import json
    from app.loadtest import http_authorization as workload

    agents = {}
    rows = {}
    online = True
    frozen = False
    calls = []
    checkpoints = []

    def http(path, body=None, key=None):
        nonlocal frozen
        if path == "/api/policies":
            assert body["velocity_max_count"] > 10502
            return 200, {}
        if path == "/api/credentials":
            (agent,) = body["agent_ids"]
            token = "private-" + agent
            agents[token] = agent
            return 200, {"credential": token}
        if path == "/api/risk/overview":
            return 200, {"guard": {"version": 0, "frozen": frozen}}
        if path == "/api/risk/guard":
            frozen = body["frozen"]
            if not frozen:
                for row in rows.values():
                    if row[4] == "pending":
                        row[4] = "mock"
                        row[6:8] = ["mock_order_" + row[0], 100]
                        row[8].append(["mock", "mock", "reserved", 100])
            return 200, {"version": body["expected_version"] + 1}
        assert path == workload.EVALUATE
        if key not in agents:
            return 401, {}
        agent = agents[key]
        if body["agent_id"] != agent:
            return 403, {}
        if not online:
            return 503, {}
        rid = body["request_id"]
        blocked = body["amount"] > 1000
        verdict = "BLOCK" if blocked else "APPROVE"
        row = [rid, agent, "actor_" + agent, verdict, None, None, None, None, None]
        if not blocked:
            row[4:] = [
                "pending",
                100,
                None,
                None,
                [["pending", "reserved", "available", 100]],
            ]
            if not frozen:
                row[4] = "mock"
                row[6:8] = ["mock_order_" + rid, 100]
                row[8].append(["mock", "mock", "reserved", 100])
        rows.setdefault(rid, row)
        return 200, {"request_id": rid, "verdict": verdict}

    def compose(command, *args):
        nonlocal online
        if command == "exec":
            assert "ZCARD" in args
            return b"1"
        assert args == ("redis",)
        online = command == "start"

    def measure(offer, *, rate, seconds, workers, trace, isolated, warm_connection):
        calls.append((rate, seconds, workers))
        for i in range(rate * seconds):
            if drop and i == 1:
                continue
            assert offer(i) == ("BLOCK" if i % 5 == 4 else "APPROVE")
        return dict(started=rate * seconds - int(drop), failed=0, meets_target=not drop)

    monkeypatch.setattr(workload, "measure", measure)
    monkeypatch.setattr(
        workload,
        "snapshot",
        lambda _, prefix: [r for k, r in rows.items() if k.startswith(prefix)],
    )
    timed = []

    def timed_http(label, index):
        def send(path, body, *, key):
            timed.append(label)
            return http(path, body, key=key)

        return send

    policy = {"velocity_max_count": 1000}
    report = workload.run(
        http,
        compose,
        lambda: None,
        policy,
        lambda rid: dict(request_id=rid),
        profile="pilot",
        timed_http=timed_http,
        checkpoint=lambda obj: checkpoints.append(json.dumps(obj)),
    )
    assert timed == ["steady"] * (36000 - drop) + ["burst"] * (6000 - drop)
    assert calls == [(20, 1800, 8), (100, 60, 8)]
    assert len(agents) == 4 and policy == {"velocity_max_count": 1000}
    assert report["reconciled_requests"] == 42008 - 2 * drop
    assert report["mock_orders"] == 33608 - 2 * drop
    assert report["status"] == ("missed_target" if drop else "passed")
    assert [json.loads(s)["status"] for s in checkpoints] == [
        "incomplete",
        "incomplete",
        report["status"],
    ]
    assert all("private-" not in s for s in checkpoints)
    assert not workload.meets_target(dict(report, replays=0))


@pytest.mark.parametrize(
    "first,second,pinned",
    [
        ((None, [0, 1, 2]), (None, [0, 1, 2]), False),
        ((None, [0]), (None, [0]), False),
        (("0", [0]), ("2", [2]), True),
        (("2", [3]), ("3", [3]), None),
        (("2", [2]), ("2", [2]), None),
        (("0", [0]), (None, [1]), None),
        (("0,1", [0, 1]), ("2", [2]), None),
    ],
)
def test_http_pilot_replica_affinity(first, second, pinned):
    import json
    from app.loadtest.http_authorization import replica_affinity

    def compose(command, flag, replica, executable, option, probe):
        assert (command, flag, executable, option) == ("exec", "-T", "python", "-c")
        assert "sched_getaffinity(1)" in probe
        return json.dumps({"backend1": first, "backend2": second}[replica]).encode()

    if pinned is None:
        with pytest.raises(AssertionError):
            replica_affinity(compose)
    else:
        assert replica_affinity(compose) == {
            "pinned": pinned,
            "allowed_cpus": {"backend1": first[1], "backend2": second[1]},
        }


@pytest.mark.parametrize(
    "disabled", [None, "fsync", "synchronous_commit", "full_page_writes"]
)
def test_pilot_requires_durable_database(disabled):
    import json
    from app.loadtest.http_authorization import database_profile

    profile = dict(
        fsync="on", synchronous_commit="on", full_page_writes="on", wal_buffers_full=23
    )

    def compose(*args):
        assert "pg_stat_wal" in args[-1]
        return json.dumps(profile).encode()

    if disabled:
        profile[disabled] = "off"
        with pytest.raises(AssertionError, match="durability"):
            database_profile(compose)
    else:
        assert database_profile(compose) == profile


@pytest.mark.parametrize("local", [False, None, True])
def test_scram_required_before_startup_and_during_socket_pilot(local):
    from unittest.mock import Mock
    import json
    from app.ops.initialize import verify_local_scram
    from app.loadtest.http_authorization import database_profile

    db = Mock()
    db.scalar.return_value = local
    profile = dict(
        socket_connections=20,
        runtime_connections=20,
        local_scram=local,
        fsync="on",
        synchronous_commit="on",
        full_page_writes="on",
    )

    def compose(*args):
        return json.dumps(profile).encode()

    if local:
        verify_local_scram(db)
        assert database_profile(compose) == profile
        profile["socket_connections"] = 19
    else:
        with pytest.raises(RuntimeError, match="SCRAM"):
            verify_local_scram(db)
    with pytest.raises(AssertionError, match="SCRAM"):
        database_profile(compose)
