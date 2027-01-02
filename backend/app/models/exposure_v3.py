"""Revision 0021 applies service visibility once per projection query."""

import sqlalchemy as sa

from app.models import exposure_v1, exposure_v2

_SERVICE = (
    "(NULLIF(current_setting('sentinel.scope',true),'')::jsonb->>'role')='service'"
)


def set_service_policy(conn, name, *, once):
    if name not in ("payment_exposure", "attempt_minutes"):
        raise ValueError("Unexpected exposure projection")
    if conn.dialect.name == "postgresql":
        predicate = f"(SELECT {_SERVICE})" if once else _SERVICE
        conn.exec_driver_sql(
            f"ALTER POLICY service_access ON {name} USING ({predicate})"
        )


def install(target, conn, **kwargs):
    set_service_policy(conn, target.name, once=True)


def table(metadata):
    exposure = exposure_v2.table(metadata)
    sa.event.listen(exposure, "after_create", install)
    return exposure


def attempts_table(metadata):
    attempts = exposure_v1.attempts_table(metadata)
    sa.event.listen(attempts, "after_create", install)
    return attempts
