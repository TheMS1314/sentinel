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
    if enabled == "0" or gc.get_freeze_count():
        yield
        return
    # Only call before starting application threads, DB sessions and requests.
    # Leave automatic collection and thresholds unchanged for new allocations.
    gc.collect()
    gc.freeze()
    try:
        yield
    finally:
        gc.unfreeze()
