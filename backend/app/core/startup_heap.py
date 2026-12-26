"""Optional CPython startup tuning for long-lived, dedicated worker processes."""

from contextlib import contextmanager
import gc
import os


@contextmanager
def startup_heap():
    """Exclude already loaded modules from future cyclic scans, never requests."""
    enabled = os.getenv("SENTINEL_FREEZE_STARTUP_HEAP", "0")
    if enabled not in ("0", "1"):
        raise ValueError("SENTINEL_FREEZE_STARTUP_HEAP must be 0 or 1")
    if enabled == "0":
        yield False
        return
    # Only call before starting application threads, DB sessions and requests.
    # Leave automatic collection and thresholds unchanged for new allocations.
    # CPython can start with pre-frozen objects even in a fresh interpreter.
    # Their presence says nothing about modules loaded since startup.
    from sqlalchemy.orm import configure_mappers

    configure_mappers()
    inherited = gc.get_freeze_count()
    gc.collect()
    gc.freeze()
    try:
        yield True
    finally:
        # unfreeze() would also thaw an inherited permanent generation.
        if not inherited:
            gc.unfreeze()
