from threading import BoundedSemaphore
from unittest.mock import MagicMock
import pytest

from app.loadtest import paced, http_connections


def test_overlapping_drops_count_distinct_admissions_once(monkeypatch):
    monkeypatch.setattr(paced, "perf_counter", lambda: 1.0)
    slots = BoundedSemaphore(2)
    trace = paced.SlotTrace()
    clock = paced._Schedule(10, 1, slots, False, trace)
    assert clock.claim(0, 1) == (0, 1)
    trace.begin(0)
    assert clock.claim(1, 1) == (1, 1)
    assert clock.claim(2, 1) is None
    trace.begin(1)
    assert clock.claim(3, 1) is None
    assert clock.claim(4, 0) is None  # late while full
    trace.release(slots, 0)
    assert clock.claim(5, 1) == (5, 1)
    assert clock.claim(6, 1) is None
    trace.release(slots, 1)
    trace.release(slots, 5)
    assert not trace.held
    assert clock.saturated == trace.events == 3 and clock.late == 1
    assert trace.affected == {0, 1, 5}
    assert trace.longest == 2 and trace.queued == 2


def test_connection_reuse_and_no_payment_retry(monkeypatch):
    connection = MagicMock()
    factory = MagicMock(return_value=connection)
    monkeypatch.setattr(http_connections, "HTTPConnection", factory)
    client = http_connections.WorkerConnections()
    response = connection.getresponse.return_value.__enter__.return_value
    response.status = 200
    response.headers = {"X-Request-ID": "test"}
    response.read.return_value = b"{}"
    for key in ("a", "b"):
        assert client.post("/test", b"body", {"X-API-Key": key}) == (200, "test", b"{}")
    assert client.reused == 1
    factory.assert_called_once_with("127.0.0.1", 8000, timeout=40)
    assert connection.request.call_args.kwargs["headers"] == {"X-API-Key": "b"}
    connection.getresponse.side_effect = ConnectionResetError()
    with pytest.raises(ConnectionResetError):
        client.post("/test", b"body", {})
    assert connection.request.call_count == 3
    connection.close.assert_called_once()


def test_spawned_clock_tracks_occupied_slots(monkeypatch):
    import os
    from time import sleep

    cores = sorted(getattr(os, "sched_getaffinity", lambda _: set())(0))
    if len(cores) < 2:
        pytest.skip("Two Linux CPUs required")
    monkeypatch.setenv("SENTINEL_LOAD_CLOCK_CPU", str(cores[0]))
    monkeypatch.setenv("SENTINEL_LOAD_BACKUP_CPU", str(cores[1]))
    trace = paced.SlotTrace()
    calls = []

    def submit(index):
        calls.append(index)
        sleep(1.1)
        return "APPROVE"

    report = paced.measure(
        submit, rate=4, seconds=1, workers=1, isolated=True, trace=trace
    )
    assert trace.summary()["peak_reserved"] == 1
    assert report["isolated_clock"] and calls == [0]
    assert report["dropped_saturated"] == trace.events == 3
    assert trace.longest == 3 and trace.affected == {0}
    assert not any(trace.states)
    assert not report["meets_target"]


def test_shared_trace_separates_ipc_delay_from_running_work():
    trace = paced.SlotTrace()
    trace.share(5)
    slots = BoundedSemaphore(1)
    assert trace.reserve(slots, 0)
    assert not trace.reserve(slots, 1)
    trace.begin(0)
    assert not trace.reserve(slots, 2)
    trace.release(slots, 0)
    assert trace.reserve(slots, 3)
    trace.begin(3)
    assert not trace.reserve(slots, 4)
    trace.release(slots, 3)
    assert trace.queued == 1 and trace.affected == {0, 3}
    assert not any(trace.states)


def test_tcp_warmup_sends_no_payment_and_counts_only_actual_reuse(monkeypatch):
    conn = MagicMock()
    monkeypatch.setattr(http_connections, "HTTPConnection", lambda *a, **kw: conn)
    client = http_connections.WorkerConnections()
    with client.warm():
        conn.connect.assert_called_once()
        conn.request.assert_not_called()
    client.post("/test", b"body", {})
    assert client.reused == 0
    client.post("/test", b"body", {})
    assert client.reused == 1
    client.close()
    conn.close.assert_called_once()


def test_occupancy_counts_admissions_over_reference_limit():
    slots = BoundedSemaphore(10)
    trace = paced.SlotTrace()
    trace.share(12)
    for i in range(10):
        assert trace.reserve(slots, i)
    assert not trace.reserve(slots, 10)
    trace.release(slots, 0)
    assert trace.reserve(slots, 11)
    assert trace.summary()["peak_reserved"] == 10
    assert trace.summary()["admissions_above_eight"] == 3
    assert trace.events == 1


def test_paired_primary_yields_until_due_without_changing_deadline(monkeypatch):
    ticks = iter([1.0, 1.9996, 1.9999, 2.0])
    sleeps = []
    monkeypatch.setattr(paced, "perf_counter", lambda: next(ticks))
    monkeypatch.setattr(paced, "sleep", sleeps.append)
    paced._yield_until(2.0)
    assert sleeps == [pytest.approx(0.99925), 0, 0]
    monkeypatch.setattr(paced, "perf_counter", lambda: 2.01)
    paced._yield_until(2.0)
    assert len(sleeps) == 3
