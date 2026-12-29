"""Prove restricted runtime authority with PostgreSQL, not a SQL string snapshot."""

import secrets
import uuid
import pytest
import sqlalchemy as sa
from app.models.db import engine, Base
from app.ops.db_privileges import provision, validate


def test_runtime_role_cannot_rewrite_or_erase_audit_or_create_schema_objects():
    if engine.dialect.name != "postgresql":
        pytest.skip("Dedicated PostgreSQL test database is required")
    Base.metadata.create_all(engine)
    # Alembic metadata is separate from ORM metadata in the normal test database.
    with engine.begin() as c:
        c.exec_driver_sql(
            "CREATE TABLE IF NOT EXISTS alembic_version(version_num VARCHAR PRIMARY KEY)"
        )
    role = "runtime_test_" + uuid.uuid4().hex[:12]
    password = secrets.token_urlsafe(32)
    runtime = None
    try:
        provision(engine, role, password)
        runtime = sa.create_engine(
            engine.url.set(username=role, password=password), hide_parameters=True
        )
        from sqlalchemy.orm import Session

        with Session(runtime) as db:
            validate(db)
        for statement in (
            "CREATE TABLE public.forbidden_runtime_table(id INT)",
            "DELETE FROM public.transactions WHERE false",
            "INSERT INTO risk_observations DEFAULT VALUES",
            "UPDATE risk_observations SET amount=1 WHERE false",
            "DELETE FROM risk_observations WHERE false",
            "TRUNCATE risk_observations",
            "INSERT INTO attempt_minutes DEFAULT VALUES",
            "UPDATE attempt_minutes SET attempts=0 WHERE false",
            "DELETE FROM attempt_minutes WHERE false",
            "INSERT INTO payment_exposure DEFAULT VALUES",
            "UPDATE payment_exposure SET amount_paise=0 WHERE false",
            "DELETE FROM payment_exposure WHERE false",
            "INSERT INTO ledger_transfers DEFAULT VALUES",
            "UPDATE ledger_transfers SET amount_paise=0 WHERE false",
            "DELETE FROM ledger_transfers WHERE false",
            "UPDATE delivery_receipts SET actor='other' WHERE false",
            "DELETE FROM delivery_receipts WHERE false",
            "UPDATE settlement_lines SET refund_delta=1 WHERE false",
            "UPDATE public.approval_deliveries SET payload='{}' WHERE false",
            "DELETE FROM public.approval_deliveries WHERE false",
            "TRUNCATE public.risk_control_events",
            "UPDATE public.decisions SET verdict='APPROVE' WHERE false",
            "UPDATE public.payments SET amount_paise=1 WHERE false",
        ):
            with runtime.connect() as c:
                with pytest.raises(sa.exc.DBAPIError):
                    c.exec_driver_sql(statement)
        with engine.begin() as c:
            c.exec_driver_sql(f'GRANT UPDATE(amount) ON risk_observations TO "{role}"')
        with Session(runtime) as db:
            with pytest.raises(RuntimeError, match="behavioral history"):
                validate(db)
        with engine.begin() as c:
            c.exec_driver_sql(
                f'REVOKE UPDATE(amount) ON risk_observations FROM "{role}"'
            )
        with runtime.begin() as c:
            c.exec_driver_sql(
                "UPDATE public.decisions SET razorpay_status='not_sent' WHERE false"
            )
            c.exec_driver_sql(
                "UPDATE public.decisions SET approval_workflow=NULL WHERE false"
            )
            c.exec_driver_sql("DELETE FROM public.evaluation_jobs WHERE false")
            c.exec_driver_sql("SELECT * FROM public.service_credentials LIMIT 1")
        with engine.begin() as c:
            c.exec_driver_sql(
                f'GRANT UPDATE(amount_paise) ON ledger_transfers TO "{role}"'
            )
        with Session(runtime) as db:
            with pytest.raises(RuntimeError, match="directly write the journal"):
                validate(db)
    finally:
        if runtime is not None:
            runtime.dispose()
        with engine.begin() as c:
            c.exec_driver_sql('DROP OWNED BY "' + role + '"')
            c.exec_driver_sql('DROP ROLE "' + role + '"')
