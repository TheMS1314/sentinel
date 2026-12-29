"""Provision reviewed grants using a deployment-only connection, never the HTTP API."""

import os
from psycopg2 import sql
from sqlalchemy import text

IMMUTABLE = (
    "delivery_receipts",
    "settlement_lines",
    "organizations",
    "budget_plans",
    "teams",
    "transactions",
    "review_events",
    "provider_events",
    "intelligence_assessments",
    "dispatch_claims",
    "risk_control_events",
    "provider_evidence",
)
MUTABLE = (
    "finance_scan",
    "merchant_risk_profiles",
    "threat_indicators",
    "dispatch_guard",
    "evaluation_jobs",
    "service_credentials",
    "merchant_identities",
    "incidents",
    "alert_deliveries",
    "provider_bindings",
)
LIMITED = {
    "approval_deliveries": (
        "state",
        "attempts",
        "next_attempt_at",
        "lease_token",
        "lease_expires_at",
        "last_error",
        "delivered_at",
    ),
    "policies": ("active",),
    "decisions": (
        "approval_workflow",
        "razorpay_status",
        "razorpay_ref",
        "human_override",
        "resolved_by",
        "resolved_at",
        "resolution_reason",
    ),
    "payments": (
        "state",
        "budget_day",
        "order_id",
        "error",
        "updated_at",
        "dispatch_expires_at",
        "authorization_policy_id",
        "authorizing_credential_version",
        "authorized_merchant_version",
    ),
}
TABLES = IMMUTABLE + MUTABLE + tuple(LIMITED) + ("browser_sessions",)


def provision(engine, role, password):
    if not password or len(password) < 32:
        raise ValueError("Runtime role needs a 32+ character password")
    connection = engine.raw_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,))
            if cursor.fetchone() is None:
                cursor.execute(
                    sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(role))
                )
            cursor.execute(
                "SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.member WHERE r.rolname=%s",
                (role,),
            )
            if cursor.fetchone():
                raise ValueError("Runtime role must not belong to other database roles")
            cursor.execute(
                "SELECT 1 FROM pg_class c JOIN pg_roles r ON r.oid=c.relowner WHERE r.rolname=%s",
                (role,),
            )
            if cursor.fetchone():
                raise ValueError("Runtime role must not own database objects")
            cursor.execute(
                sql.SQL(
                    "ALTER ROLE {} WITH NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD %s"
                ).format(sql.Identifier(role)),
                (password,),
            )
            cursor.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
            cursor.execute(
                sql.SQL("REVOKE ALL ON SCHEMA public FROM {}").format(
                    sql.Identifier(role)
                )
            )
            cursor.execute(
                sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(
                    sql.Identifier(role)
                )
            )
            cursor.execute(
                sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {}").format(
                    sql.Identifier(role)
                )
            )
            # Table-level REVOKE does not erase old column grants. Clear those too.
            cursor.execute(
                "SELECT table_name,column_name FROM information_schema.columns WHERE table_schema='public'"
            )
            for table, column in cursor.fetchall():
                cursor.execute(
                    sql.SQL("REVOKE ALL ({}) ON TABLE public.{} FROM {}").format(
                        sql.Identifier(column),
                        sql.Identifier(table),
                        sql.Identifier(role),
                    )
                )
            cursor.execute(
                sql.SQL(
                    "GRANT SELECT ON public.ledger_transfers, public.payment_exposure, public.attempt_minutes, public.risk_observations TO {}"
                ).format(sql.Identifier(role))
            )
            for table in TABLES:
                cursor.execute(
                    sql.SQL("GRANT SELECT, INSERT ON TABLE public.{} TO {}").format(
                        sql.Identifier(table), sql.Identifier(role)
                    )
                )
            for table in MUTABLE:
                cursor.execute(
                    sql.SQL("GRANT UPDATE ON TABLE public.{} TO {}").format(
                        sql.Identifier(table), sql.Identifier(role)
                    )
                )
            for table, columns in LIMITED.items():
                cursor.execute(
                    sql.SQL("GRANT UPDATE ({}) ON TABLE public.{} TO {}").format(
                        sql.SQL(",").join(map(sql.Identifier, columns)),
                        sql.Identifier(table),
                        sql.Identifier(role),
                    )
                )
            for table in ("evaluation_jobs", "browser_sessions"):
                cursor.execute(
                    sql.SQL("GRANT DELETE ON TABLE public.{} TO {}").format(
                        sql.Identifier(table), sql.Identifier(role)
                    )
                )
            cursor.execute(
                sql.SQL("GRANT SELECT ON public.alembic_version TO {}").format(
                    sql.Identifier(role)
                )
            )
            cursor.execute(
                sql.SQL(
                    "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {}"
                ).format(sql.Identifier(role))
            )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def validate(db):
    """Reject owner/superuser, schema creation and dangerous historical writes."""
    if db.bind.dialect.name != "postgresql":
        raise RuntimeError("Restricted runtime authority requires PostgreSQL")
    if db.execute(
        text(
            """SELECT has_table_privilege(current_user,'public.ledger_transfers','DELETE,TRUNCATE,TRIGGER')
                OR has_any_column_privilege(current_user,'public.ledger_transfers','INSERT,UPDATE')"""
        )
    ).scalar_one():
        raise RuntimeError("Runtime cannot directly write the journal")
    if not db.execute(
        text("""
        SELECT has_table_privilege(current_user,'public.ledger_transfers','SELECT')
           AND has_table_privilege(current_user,'public.settlement_lines','SELECT')
           AND has_table_privilege(current_user,'public.settlement_lines','INSERT')
           AND has_table_privilege(current_user,'public.delivery_receipts','SELECT')
           AND has_table_privilege(current_user,'public.delivery_receipts','INSERT')
           AND has_table_privilege(current_user,'public.finance_scan','SELECT')
           AND has_table_privilege(current_user,'public.finance_scan','INSERT')
           AND has_table_privilege(current_user,'public.finance_scan','UPDATE')
        """)
    ).scalar_one():
        raise RuntimeError("Runtime finance grants missing. Reapply database grants")
    if db.execute(
        text("""
        SELECT NOT has_table_privilege(current_user,'public.attempt_minutes','SELECT')
            OR has_table_privilege(current_user,'public.attempt_minutes','DELETE,TRUNCATE,TRIGGER')
            OR has_any_column_privilege(current_user,'public.attempt_minutes','INSERT,UPDATE')
            OR NOT EXISTS (SELECT FROM pg_trigger WHERE tgrelid='public.transactions'::regclass
              AND tgname='attempt_minutes_change' AND tgenabled IN ('O','A'))
            OR NOT has_table_privilege(current_user,'public.payment_exposure','SELECT')
            OR has_table_privilege(current_user,'public.payment_exposure','DELETE,TRUNCATE,TRIGGER')
            OR has_any_column_privilege(current_user,'public.payment_exposure','INSERT,UPDATE')
            OR NOT EXISTS (SELECT FROM pg_trigger WHERE tgrelid='public.payments'::regclass
              AND tgname='payment_exposure_change' AND tgenabled IN ('O','A'))
    """)
    ).scalar_one():
        raise RuntimeError("Unsafe payment exposure grants or missing trigger")
    if db.execute(
        text("""
        SELECT NOT has_table_privilege(current_user,'public.risk_observations','SELECT')
            OR has_table_privilege(current_user,'public.risk_observations','DELETE,TRUNCATE,TRIGGER')
            OR has_any_column_privilege(current_user,'public.risk_observations','INSERT,UPDATE')
            OR NOT (SELECT relrowsecurity FROM pg_class WHERE oid='public.risk_observations'::regclass)
            OR NOT EXISTS (SELECT FROM pg_trigger WHERE tgrelid='public.payments'::regclass
              AND tgname='risk_observations_change' AND tgenabled IN ('O','A'))
    """)
    ).scalar_one():
        raise RuntimeError("Unsafe behavioral history grants or missing protection")
    triggers = db.execute(
        text("""
        SELECT count(*) FROM pg_trigger WHERE tgenabled IN ('O','A') AND
        ((tgrelid='public.payments'::regclass AND tgname IN ('ledger_reserve','ledger_transition'))
        OR (tgrelid='public.settlement_lines'::regclass AND tgname='ledger_refund'))
        """)
    ).scalar_one()
    if triggers != 3:
        raise RuntimeError("Missing or disabled ledger trigger")
    elevated = db.execute(
        text(
            "SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
        )
    ).scalar_one()
    writable = db.execute(
        text(
            "SELECT has_schema_privilege(current_user,'public','CREATE') OR has_column_privilege(current_user,'public.decisions','verdict','UPDATE') OR has_column_privilege(current_user,'public.payments','amount_paise','UPDATE')"
        )
    ).scalar_one()
    erasable = any(
        db.execute(
            text(
                "SELECT has_table_privilege(current_user,:table,'DELETE') OR has_table_privilege(current_user,:table,'TRUNCATE')"
            ),
            {"table": "public." + table},
        ).scalar_one()
        for table in IMMUTABLE + ("decisions", "payments", "policies")
    )
    immutable_updates = any(
        db.execute(
            text("SELECT has_any_column_privilege(current_user,:table,'UPDATE')"),
            {"table": "public." + table},
        ).scalar_one()
        for table in IMMUTABLE
    )
    memberships = db.execute(
        text(
            "SELECT EXISTS(SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.member WHERE r.rolname=current_user)"
        )
    ).scalar_one()
    if not db.execute(
        text(
            "SELECT has_column_privilege(current_user,'public.decisions','approval_workflow','UPDATE') AND has_column_privilege(current_user,'public.approval_deliveries','state','UPDATE')"
        )
    ).scalar_one():
        raise RuntimeError("Runtime approval grants missing. Reapply database grants")
    if elevated or writable or erasable or immutable_updates or memberships:
        raise RuntimeError(
            "Runtime database role has excessive privileges; use the provisioned restricted role"
        )


if __name__ == "__main__":
    from app.core.env import load_env

    load_env()
    from app.models.db import engine

    provision(
        engine,
        os.environ.get("SENTINEL_RUNTIME_DB_ROLE", "sentinel_runtime"),
        os.environ.get("SENTINEL_RUNTIME_DB_PASSWORD", ""),
    )
    print("Runtime database grants applied; no credential was printed")


def validate_tenant_reads(db):
    """Check that row security actually applies to the deployed runtime role."""
    protected = {
        "finance_scan",
        "ledger_transfers",
        "payment_exposure",
        "attempt_minutes",
        "delivery_receipts",
        "settlement_lines",
        "approval_deliveries",
        "teams",
        "organizations",
        "budget_plans",
        "policies",
        "merchant_identities",
        "transactions",
        "decisions",
        "payments",
        "review_events",
        "intelligence_assessments",
    }
    enabled = set(
        db.execute(
            text("""
        SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_policy p ON p.polrelid=c.oid
        WHERE n.nspname='public' AND row_security_active(c.oid)
        GROUP BY c.relname HAVING count(*)=2 AND
        bool_and(p.polname IN ('service_access','scoped_reads'))
    """)
        ).scalars()
    )
    if not protected.issubset(enabled):
        raise RuntimeError("Tenant row security is incomplete for this runtime role")
