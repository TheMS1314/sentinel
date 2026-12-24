"""Incremental reconciliation. One monitor transaction owns a page and its alerts."""

from datetime import timedelta
from sqlalchemy import func
from app.core.finance import positions
from app.core.intelligence import processing_time, utc
from app.core.locking import agent_transaction
from app.core.settings import integer
from app.core.operations import MONITOR_LOCK, open_incident
from app.models.db import FinanceScan, PaymentRecord, Incident

PAGE_SIZE = 200
GRACE = timedelta(hours=24)
KINDS = (
    "ledger_integrity",
    "statement_overdue",
    "delivery_overdue",
    "receipt_mismatch",
)


def status(db):
    row = db.get(FinanceScan, 1)
    if row is None:
        return None
    now = processing_time(db)
    interval = integer("SENTINEL_MONITOR_INTERVAL_SECONDS", 30, maximum=300)
    return dict(
        stalled=now - utc(row.checked_at) > timedelta(seconds=interval * 3 + 60),
        overdue=now - utc(row.completed_at or row.started_at) > timedelta(days=1),
        checked=row.checked,
        flagged=row.flagged,
        in_progress=row.after_id is not None,
        started_at=utc(row.started_at),
        checked_at=utc(row.checked_at),
        completed_at=utc(row.completed_at) if row.completed_at else None,
    )


def scan(db):
    with agent_transaction(db, MONITOR_LOCK):
        now = processing_time(db)
        row = db.get(FinanceScan, 1, populate_existing=True)
        if row is None:
            row = FinanceScan(id=1)
        if row.after_id is None:
            row.started_at = now
            row.checked = row.flagged = 0
            # A finite upper bound prevents new requests from extending a pass forever.
            row.through_id = db.query(func.max(PaymentRecord.request_id)).scalar()
        row.checked_at = now
        db.add(row)
        ids = []
        if row.through_id is not None:
            q = db.query(PaymentRecord.request_id).filter(
                PaymentRecord.request_id <= row.through_id
            )
            if row.after_id is not None:
                q = q.filter(PaymentRecord.request_id > row.after_id)
            ids = [
                r[0] for r in q.order_by(PaymentRecord.request_id).limit(PAGE_SIZE + 1)
            ]
        if ids:
            checked, flagged = _inspect(db, ids[:PAGE_SIZE], now)
            row.checked += checked
            row.flagged += flagged
        if len(ids) > PAGE_SIZE:
            row.after_id = ids[PAGE_SIZE - 1]
        else:
            row.completed_at = processing_time(db)
            row.after_id = row.through_id = None


def _inspect(db, ids, now):
    active = {
        (r.entity_id, r.kind): r
        for r in db.query(Incident).filter(
            Incident.entity_id.in_(ids),
            Incident.kind.in_(KINDS),
            Incident.condition_active.is_(True),
        )
    }
    checked = flagged = 0
    for report, captured_at in positions(db, ids):
        checked += 1
        rid = report["request_id"]
        issues = set(report["issues"])
        findings = {}
        if issues & {"ledger_mismatch", "transaction_amount_mismatch"}:
            findings["ledger_integrity"] = (
                "critical",
                "Payment, transaction and journal disagree. Inspect the financial audit.",
            )
        if (
            "statement_missing" in issues
            and captured_at
            and utc(captured_at) <= now - GRACE
        ):
            findings["statement_overdue"] = (
                "warning",
                "Capture has no matched statement after 24 hours. Check test order evidence.",
            )
        if report["fulfillment"] == "mismatch":
            findings["receipt_mismatch"] = (
                "critical",
                "Receipt does not match the recorded payment. Inspect delivery evidence.",
            )
        elif (
            report["fulfillment"] in {"awaiting_receipt", "merchant_unbound"}
            and captured_at
            and utc(captured_at) <= now - GRACE
        ):
            findings["delivery_overdue"] = (
                "warning",
                "No matched delivery receipt after 24 hours. Investigate fulfillment without reordering.",
            )
        if findings:
            flagged += 1
        for kind in KINDS:
            incident = active.get((rid, kind))
            if kind in findings:
                if incident is None:
                    open_incident(db, kind, rid, *findings[kind])
                else:
                    incident.last_seen = now
            elif incident is not None:
                incident.condition_active = False
    return checked, flagged
