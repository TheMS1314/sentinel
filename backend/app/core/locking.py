"""Per-agent cross-replica transaction lock, including first policy creation."""

from contextlib import contextmanager, nullcontext
from hashlib import sha256
from threading import RLock
from sqlalchemy import text
from app.core.payment_timing import phase

_LOCK = text("SELECT pg_advisory_xact_lock(:key)")
_SHARED_LOCK = text("SELECT pg_advisory_xact_lock_shared(:key)")
_local = RLock()  # SQLite is used only by isolated unit tests.


@contextmanager
def agent_transaction(db, agent_id, *, shared=False):
    postgres = db.bind.dialect.name == "postgresql"
    with nullcontext() if postgres else _local:
        try:
            if postgres:
                key = int.from_bytes(
                    sha256(agent_id.encode()).digest()[:8], "big", signed=True
                )
                statement = _SHARED_LOCK if shared else _LOCK
                with phase("guard_lock" if shared else "agent_lock"):
                    db.execute(statement, {"key": key})
            # Measure from acquisition response through commit acknowledgement.
            # Keep the network guard's shared lock out of per-agent measurements.
            with phase("agent_held") if postgres and not shared else nullcontext():
                yield
                with phase("claim_commit" if shared else "authorization_commit"):
                    db.commit()
        except BaseException:
            db.rollback()
            raise
