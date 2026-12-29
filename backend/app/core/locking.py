"""Per-agent cross-replica transaction lock, including first policy creation."""

from contextlib import contextmanager, nullcontext
from hashlib import sha256
from threading import RLock
from sqlalchemy import text
from app.core.payment_timing import phase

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
                statement = (
                    "SELECT pg_advisory_xact_lock_shared(:key)"
                    if shared
                    else "SELECT pg_advisory_xact_lock(:key)"
                )
                with phase("guard_lock" if shared else "agent_lock"):
                    db.execute(text(statement), {"key": key})
            yield
            with phase("claim_commit" if shared else "authorization_commit"):
                db.commit()
        except BaseException:
            db.rollback()
            raise
