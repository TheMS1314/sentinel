"""Request-local cumulative wall times. No parameters, SQL or payment IDs."""

from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter_ns

_current = ContextVar("payment_timings", default=None)


@contextmanager
def capture():
    # The synchronous endpoint runs in a worker with a copy of the ASGI context.
    values = {}
    token = _current.set(values)
    try:
        yield values
    finally:
        _current.reset(token)


@contextmanager
def phase(name):
    values = _current.get()
    if values is None:
        yield
        return
    start = perf_counter_ns()
    try:
        yield
    finally:
        values[name] = values.get(name, 0) + perf_counter_ns() - start
