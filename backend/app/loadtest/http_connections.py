"""Optional per-worker connections for the disposable loopback pilot."""

from http.client import HTTPConnection
from threading import Lock, local
from time import monotonic


class WorkerConnections:
    def __init__(self):
        self.worker = local()
        self.opened = []
        self.lock = Lock()
        self.reused = 0

    def post(self, path, body, headers):
        conn = getattr(self.worker, "conn", None)
        if conn is None:
            conn = HTTPConnection("127.0.0.1", 8000, timeout=40)
            self.worker.conn = conn
            with self.lock:
                self.opened.append(conn)
        elif conn.sock is not None:
            if monotonic() - self.worker.last >= 5:
                # The Compose gateway retires idle client connections at 10 s.
                conn.close()
            else:
                with self.lock:
                    self.reused += 1
        try:
            conn.request("POST", path, body=body, headers=headers)
            with conn.getresponse() as response:
                raw = response.read()
                self.worker.last = monotonic()
                return response.status, response.headers.get("X-Request-ID"), raw
        except BaseException:
            # Never replay a payment after an ambiguous transport failure.
            conn.close()
            raise

    def close(self):
        for conn in self.opened:
            conn.close()
