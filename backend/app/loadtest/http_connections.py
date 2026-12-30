"""Optional per-worker connections for the disposable loopback pilot."""

from contextlib import contextmanager
from http.client import HTTPConnection
from threading import Lock, local
from time import monotonic


class WorkerConnections:
    def __init__(self):
        self.worker = local()
        self.opened = []
        self.lock = Lock()
        self.reused = 0

    def _connection(self):
        conn = getattr(self.worker, "conn", None)
        if conn is None:
            conn = HTTPConnection("127.0.0.1", 8000, timeout=40)
            self.worker.conn = conn
            with self.lock:
                self.opened.append(conn)
        return conn

    @contextmanager
    def warm(self):
        """Open only a TCP connection, without sending a payment or credentials."""
        conn = self._connection()
        conn.connect()
        self.worker.last = monotonic()
        yield

    def post(self, path, body, headers):
        conn = self._connection()
        if conn.sock is not None and hasattr(self.worker, "last"):
            if monotonic() - self.worker.last >= 5:
                # The Compose gateway retires idle client connections at 10 s.
                conn.close()
            else:
                with self.lock:
                    self.reused += int(getattr(self.worker, "sent", False))
        try:
            conn.request("POST", path, body=body, headers=headers)
            with conn.getresponse() as response:
                raw = response.read()
                self.worker.sent = True
                self.worker.last = monotonic()
                return response.status, response.headers.get("X-Request-ID"), raw
        except BaseException:
            # Never replay a payment after an ambiguous transport failure.
            conn.close()
            raise

    def close(self):
        for conn in self.opened:
            conn.close()
