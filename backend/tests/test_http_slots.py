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
