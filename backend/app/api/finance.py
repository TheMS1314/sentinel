"""Administrator-only reconciliation of normalized INR test statements."""

from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Response, Query
from pydantic import BaseModel, ConfigDict, Field
from app.core.finance import reconcile
from sqlalchemy.orm import Session
from app.core.auth import require_api_key, assert_current_principal, Principal
from app.core.intelligence import processing_time, utc
from app.core.locking import agent_transaction
from app.core.operations import MONITOR_LOCK, open_incident
from app.core.rate_limit import enforce_rate_limit
from app.core.schemas import ID
from app.models.db import (
    get_session,
    DeliveryReceipt,
    TransactionRecord,
    PaymentRecord as Payment,
    LedgerTransfer as Entry,
    SettlementLine as Line,
)


def admin(response: Response, principal: Principal = Depends(require_api_key)):
    principal.require("admin")
    response.headers["Cache-Control"] = "no-store"
    return principal


router = APIRouter(
    prefix="/finance", dependencies=[Depends(admin), Depends(enforce_rate_limit)]
)


class Statement(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    line_id: ID
    request_id: ID
    order_id: str = Field(pattern=r"^order_[A-Za-z0-9]{1,122}$")
    currency: Literal["INR"]
    gross_paise: int = Field(gt=0, le=100_000_000_000)
    refunded_paise: int = Field(ge=0, le=100_000_000_000)


def line_view(row):
    return dict(
        line_id=row.line_id,
        request_id=row.request_id,
        order_id=row.order_id,
        gross_paise=row.gross_paise,
        refunded_paise=row.refunded_paise,
        refund_delta=row.refund_delta,
        status=row.status,
        actor=row.actor,
        created_at=utc(row.created_at),
        currency="INR",
    )


@router.get("/payments/{request_id}")
def inspect_payment(request_id: ID, db: Session = Depends(get_session)):
    with agent_transaction(db, MONITOR_LOCK):
        p = db.query(Payment).filter_by(request_id=request_id).with_for_update().first()
        if not p:
            raise HTTPException(404, "No payment reservation")
        return reconcile(db, p)


@router.post("/statements")
def ingest(
    body: Statement,
    principal: Principal = Depends(admin),
    db: Session = Depends(get_session),
):
    with agent_transaction(db, MONITOR_LOCK):
        assert_current_principal(principal, db)
        fields = body.model_dump(exclude={"currency"})
        old = db.get(Line, body.line_id)
        if old:
            if any(getattr(old, k) != v for k, v in fields.items()):
                raise HTTPException(409, "Statement ID already bound to other data")
            return line_view(old)
        p = (
            db.query(Payment)
            .filter_by(request_id=body.request_id)
            .with_for_update()
            .first()
        )
        status = "matched"
        delta = 0
        if not p:
            status = "missing_payment"
        elif p.order_id != body.order_id:
            status = "order_mismatch"
        elif p.state != "captured":
            status = "not_captured"
        elif p.amount_paise != body.gross_paise:
            status = "amount_mismatch"
        elif body.refunded_paise > body.gross_paise:
            status = "excess_refund"
        else:
            report = reconcile(db, p)
            prior = report["balances"]["refunded"]
            if set(report["issues"]) - {"statement_missing"}:
                status = "integrity_error"
            elif body.refunded_paise < prior:
                status = "refund_regression"
            else:
                delta = body.refunded_paise - prior
        row = Line(
            **fields,
            status=status,
            refund_delta=delta,
            actor=principal.subject,
            created_at=processing_time(db),
        )
        db.add(row)
        db.flush()
        if status != "matched":
            open_incident(
                db,
                "settlement_mismatch",
                body.line_id,
                "critical",
                "Settlement comparison failed: " + status,
            )
        return line_view(row)


@router.get("/statements")
def statements(
    request_id: ID | None = None,
    discrepancies: bool = False,
    before: ID | None = None,
    db: Session = Depends(get_session),
):
    q = db.query(Line)
    if request_id:
        q = q.filter_by(request_id=request_id)
    if discrepancies:
        q = q.filter(Line.status != "matched")
    if before:
        q = q.filter(Line.line_id < before)
    rows = q.order_by(Line.line_id.desc()).limit(101).all()
    return dict(
        items=[line_view(r) for r in rows[:100]],
        next_before=rows[99].line_id if len(rows) > 100 else None,
    )


@router.get("/journal")
def journal(
    request_id: ID | None = None,
    after: int = Query(0, ge=0, le=9223372036854775807),
    db: Session = Depends(get_session),
):
    q = db.query(Entry).filter(Entry.id > after)
    if request_id:
        q = q.filter_by(request_id=request_id)
    rows = q.order_by(Entry.id).limit(501).all()
    return dict(
        currency="INR",
        items=[
            dict(
                id=r.id,
                request_id=r.request_id,
                kind=r.kind,
                debit=r.debit,
                credit=r.credit,
                amount_paise=r.amount_paise,
                reference=r.reference,
                created_at=utc(r.created_at),
            )
            for r in rows[:500]
        ],
        next_after=rows[499].id if len(rows) > 500 else None,
    )


@router.get("/audit/{request_id}")
def audit(
    request_id: ID,
    principal: Principal = Depends(admin),
    db: Session = Depends(get_session),
):
    # Payment transitions and statement ingestion take this same payment row lock.
    # Stated caps keep an oversized report from being silently truncated.
    with agent_transaction(db, MONITOR_LOCK):
        assert_current_principal(principal, db)
        p = db.query(Payment).filter_by(request_id=request_id).with_for_update().first()
        if not p:
            raise HTTPException(404, "No payment reservation")
        entries = journal(request_id, 0, db)
        records = statements(request_id, False, None, db)
        if entries["next_after"] or records["next_before"]:
            raise HTTPException(
                413,
                "Use the paginated journal and statement endpoints for this request",
            )
        return dict(
            schema="sentinel.audit.v1",
            as_of=utc(processing_time(db)),
            position=reconcile(db, p),
            receipt=receipt_view(db.get(DeliveryReceipt, request_id)),
            transfers=entries["items"],
            statements=records["items"],
        )


class Receipt(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    receipt_id: ID
    request_id: ID
    order_id: str = Field(pattern=r"^order_[A-Za-z0-9]{1,122}$")
    merchant_id: ID
    currency: Literal["INR"]
    gross_paise: int = Field(gt=0, le=100_000_000_000)
    evidence_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    outcome: Literal["delivered"]


def receipt_view(row):
    if row is None:
        return None
    return dict(
        receipt_id=row.receipt_id,
        request_id=row.request_id,
        order_id=row.order_id,
        merchant_id=row.merchant_id,
        gross_paise=row.gross_paise,
        currency="INR",
        evidence_sha256=row.evidence_sha256,
        outcome="delivered",
        actor=row.actor,
        created_at=utc(row.created_at),
    )


@router.post("/receipts")
def attest_delivery(
    body: Receipt,
    principal: Principal = Depends(admin),
    db: Session = Depends(get_session),
):
    """Record operator-checked evidence. Never dispatch, refund or adjust budgets."""
    with agent_transaction(db, MONITOR_LOCK):
        assert_current_principal(principal, db)
        fields = body.model_dump(exclude={"currency", "outcome"})
        previous = db.get(DeliveryReceipt, body.request_id)
        if previous:
            if any(getattr(previous, k) != v for k, v in fields.items()):
                raise HTTPException(
                    409, "A different receipt already exists for this payment"
                )
            return receipt_view(previous)
        p = (
            db.query(Payment)
            .filter_by(request_id=body.request_id)
            .with_for_update()
            .first()
        )
        if not p:
            raise HTTPException(404, "No payment reservation")
        merchant = (
            db.query(TransactionRecord.merchant_id)
            .filter_by(request_id=body.request_id)
            .scalar()
        )
        if (
            p.state != "captured"
            or p.order_id != body.order_id
            or p.amount_paise != body.gross_paise
            or merchant != body.merchant_id
        ):
            raise HTTPException(
                409, "Receipt does not match a captured payment and registered merchant"
            )
        position = reconcile(db, p)
        if position["fulfillment"] != "awaiting_receipt" or set(position["issues"]) - {
            "statement_missing"
        }:
            raise HTTPException(
                409, "Review the payment position before recording delivery"
            )
        if (
            db.query(DeliveryReceipt)
            .filter(
                (DeliveryReceipt.receipt_id == body.receipt_id)
                | (DeliveryReceipt.evidence_sha256 == body.evidence_sha256)
                | (DeliveryReceipt.order_id == body.order_id)
            )
            .first()
        ):
            raise HTTPException(
                409, "Receipt or evidence already bound to another payment"
            )
        row = DeliveryReceipt(
            **fields, actor=principal.subject, created_at=processing_time(db)
        )
        db.add(row)
        db.flush()
        return receipt_view(row)
