"""Read-only recovery evidence. Never starts the API, workers or a gateway."""

import argparse
from collections import Counter
import hashlib
import json
import sys

from sqlalchemy import text

from app.core.settings import deployment_dispatch_paused
from app.ops.db_privileges import validate, validate_tenant_reads
from app.schema_version import SCHEMA_REVISION

# Fixed identifiers only. A paused outbox poll can refresh timestamps and errors.
TABLES = {
    "organizations": "organization_id",
    "teams": "team_id",
    "budget_plans": "organization_id, version",
    "policies": "id",
    "merchant_identities": "merchant_id",
    "transactions": "request_id",
    "decisions": "request_id",
    "payments": "request_id",
    "dispatch_claims": "request_id",
    "provider_events": "event_id",
    "ledger_transfers": "id",
    "settlement_lines": "line_id",
    "delivery_receipts": "request_id",
    "review_events": "request_id",
}
FORMAT = "sentinel.recovery.v1"


def inventory(db):
    result = {}
    for table, key in TABLES.items():
        data = "to_jsonb(r)"
        if table == "payments":
            data += " - 'updated_at' - 'error'"
        query = text(f"SELECT ({data})::text FROM public.{table} AS r ORDER BY {key}")
        digest = hashlib.sha256()
        count = 0
        with db.execute(query.execution_options(yield_per=500)) as rows:
            for (record,) in rows:
                digest.update(record.encode("utf-8"))
                digest.update(b"\n")
                count += 1
        result[table] = dict(rows=count, sha256=digest.hexdigest())
    return dict(format=FORMAT, schema=SCHEMA_REVISION, tables=result)


def findings(db):
    from app.core.finance import positions
    from app.models.db import PaymentRecord

    errors = Counter()
    review = Counter()
    after = None
    while True:
        query = db.query(PaymentRecord.request_id)
        if after is not None:
            query = query.filter(PaymentRecord.request_id > after)
        ids = [row[0] for row in query.order_by(PaymentRecord.request_id).limit(200)]
        if not ids:
            break
        after = ids[-1]
        for report, _ in positions(db, ids):
            state = report["state"]
            if state in {"pending", "processing", "created", "unknown"}:
                review[state] += 1
            elif state not in {"captured", "mock", "failed", "expired", "cancelled"}:
                errors["invalid_state"] += 1
            for issue in report["issues"]:
                if issue in {"ledger_mismatch", "transaction_amount_mismatch"}:
                    errors[issue] += 1
                elif issue == "statement_missing":
                    review[issue] += 1
            delivery = report["fulfillment"]
            if delivery == "mismatch":
                errors["receipt_mismatch"] += 1
            elif delivery in {"merchant_unbound", "awaiting_receipt"}:
                review[delivery] += 1
    for name, sql in {
        "attempt_mismatch": """WITH expected AS (
            SELECT agent_id,left(requested_at_iso,16) AS minute,count(*) AS attempts
             FROM transactions GROUP BY 1,2)
            SELECT count(*) FROM expected e FULL JOIN attempt_minutes x USING(agent_id,minute)
            WHERE coalesce(e.attempts,0) <> coalesce(x.attempts,0)""",
        "risk_history_mismatch": """WITH expected AS (
            SELECT t.id AS transaction_id, t.agent_id, t.requested_at_iso, t.amount,
                   t.requested_at_hour, t.merchant_name, t.merchant_category
            FROM transactions t JOIN payments p USING(request_id)
            WHERE p.state IN ('created','mock','captured'))
            SELECT count(*) FROM expected e FULL JOIN risk_observations x USING(transaction_id)
            WHERE (e.agent_id,e.requested_at_iso,e.amount,e.requested_at_hour,e.merchant_name,e.merchant_category)
              IS DISTINCT FROM
                  (x.agent_id,x.requested_at_iso,x.amount,x.requested_at_hour,x.merchant_name,x.merchant_category)""",
        "exposure_mismatch": """WITH expected AS (
            SELECT t.agent_id, coalesce(p.budget_day,left(t.requested_at_iso,10)) AS budget_day,
                   p.state, sum(p.amount_paise) AS amount_paise
            FROM payments p JOIN transactions t USING(request_id) GROUP BY 1,2,3)
            SELECT count(*) FROM expected e FULL JOIN payment_exposure x
            USING(agent_id,budget_day,state)
            WHERE coalesce(e.amount_paise,0) <> coalesce(x.amount_paise,0)""",
        "orphan_transfers": "SELECT count(*) FROM ledger_transfers l LEFT JOIN payments p USING(request_id) WHERE p.request_id IS NULL",
        "invalid_claims": "SELECT count(*) FROM dispatch_claims c LEFT JOIN payments p USING(request_id) WHERE p.request_id IS NULL OR c.amount_paise <> p.amount_paise OR p.state='pending'",
        "missing_decisions": "SELECT count(*) FROM payments p LEFT JOIN decisions d USING(request_id) WHERE d.request_id IS NULL",
        "invalid_matches": """SELECT count(*) FROM settlement_lines s LEFT JOIN payments p USING(request_id)
        WHERE s.status='matched' AND (p.request_id IS NULL OR p.order_id IS DISTINCT FROM s.order_id OR p.amount_paise<>s.gross_paise OR p.state<>'captured')""",
    }.items():
        count = db.scalar(text(sql))
        if count:
            errors[name] = count
    for name, sql in {
        "unresolved_holds": "SELECT count(*) FROM decisions WHERE verdict='HOLD' AND human_override IS NULL",
        "unfinished_jobs": "SELECT count(*) FROM evaluation_jobs WHERE status IN ('QUEUED','PROCESSING')",
        "approval_notifications": "SELECT count(*) FROM approval_deliveries WHERE state NOT IN ('delivered','cancelled')",
        "operational_alerts": "SELECT count(*) FROM alert_deliveries WHERE state <> 'delivered'",
        "unresolved_incidents": "SELECT count(*) FROM incidents WHERE state <> 'resolved'",
    }.items():
        count = db.scalar(text(sql))
        if count:
            review[name] = count
    return errors, review


def inspect_snapshot(db, expected=None):
    """Requires a fresh runtime session. All reads share one PostgreSQL snapshot."""
    if not deployment_dispatch_paused() or db.in_transaction():
        raise RuntimeError("Require deployment pause and a fresh session")
    with db.begin():
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        db.execute(text("SET LOCAL search_path = pg_catalog, public, pg_temp"))
        db.execute(text("SET LOCAL TIME ZONE 'UTC'"))
        db.execute(text("SET LOCAL DateStyle = 'ISO, YMD'"))
        if (
            db.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            != SCHEMA_REVISION
        ):
            raise RuntimeError("Schema revision differs")
        validate(db)
        validate_tenant_reads(db)
        if db.scalar(text("SELECT frozen FROM dispatch_guard WHERE id=1")) is not True:
            raise RuntimeError("Database guard must be frozen")
        observed_at = db.scalar(text("SELECT transaction_timestamp()")).isoformat()
        actual = inventory(db)
        errors, review = findings(db)
        if expected is not None and expected != actual:
            errors["inventory_mismatch"] = 1
        result = dict(
            observed_at=observed_at,
            schema=SCHEMA_REVISION,
            errors=dict(errors),
            review=dict(review),
            dispatch_paused=True,
        )
        if expected is None and not errors:
            result["baseline"] = actual
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["baseline", "verify"])
    args = parser.parse_args()
    try:
        from app.core.env import load_env

        load_env()
        from app.models.db import SessionLocal

        expected = None
        if args.mode == "verify":
            raw = sys.stdin.buffer.read(65537)
            if len(raw) > 65536:
                raise ValueError("Invalid baseline")
            expected = json.loads(raw)["baseline"]
            if not isinstance(expected, dict) or expected.get("format") != FORMAT:
                raise ValueError("Invalid baseline")
        with SessionLocal() as db:
            report = inspect_snapshot(db, expected)
        print(json.dumps(report, sort_keys=True))
        if report["errors"]:
            return 1
        return 2 if args.mode == "verify" and report["review"] else 0
    except Exception as exc:
        print(
            json.dumps(
                {"error": "Recovery check incomplete", "type": type(exc).__name__}
            ),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
