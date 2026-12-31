"""Read one consistent ledger snapshot for both interactive and scheduled checks."""

from sqlalchemy import func, case, select, bindparam
from app.models.db import (
    LedgerTransfer as Entry,
    PaymentRecord as Payment,
    SettlementLine as Line,
    TransactionRecord,
    DeliveryReceipt,
)

ACCOUNTS = ("available", "reserved", "captured", "mock", "refunded")


def posting(account):
    return func.coalesce(
        func.sum(
            case(
                (Entry.debit == account, Entry.amount_paise),
                (Entry.credit == account, -Entry.amount_paise),
                else_=0,
            )
        ),
        0,
    )


def _position_query():
    ids = bindparam("position_ids", expanding=True)
    # Aggregate independently so joining statement lines never multiplies transfers.
    journal = (
        select(
            Entry.request_id,
            *(posting(a).label(a) for a in ACCOUNTS),
            func.min(case((Entry.debit == "captured", Entry.created_at))).label(
                "captured_at"
            ),
        )
        .filter(Entry.request_id.in_(ids))
        .group_by(Entry.request_id)
        .subquery()
    )
    lines = (
        select(
            Line.request_id,
            func.max(Line.refunded_paise).label("refund"),
            func.count(Line.line_id).label("matched"),
        )
        .filter(Line.request_id.in_(ids), Line.status == "matched")
        .group_by(Line.request_id)
        .subquery()
    )
    rows = (
        select(
            Payment.request_id,
            Payment.state,
            Payment.amount_paise,
            Payment.order_id,
            TransactionRecord.amount,
            TransactionRecord.merchant_id,
            DeliveryReceipt.receipt_id,
            DeliveryReceipt.order_id.label("receipt_order"),
            DeliveryReceipt.merchant_id.label("receipt_merchant"),
            DeliveryReceipt.gross_paise.label("receipt_gross"),
            lines.c.refund,
            lines.c.matched,
            journal.c.captured_at,
            *(journal.c[a] for a in ACCOUNTS),
        )
        .outerjoin(
            TransactionRecord,
            TransactionRecord.request_id == Payment.request_id,
        )
        .outerjoin(DeliveryReceipt, DeliveryReceipt.request_id == Payment.request_id)
        .outerjoin(journal, journal.c.request_id == Payment.request_id)
        .outerjoin(lines, lines.c.request_id == Payment.request_id)
        .filter(Payment.request_id.in_(ids))
        .order_by(Payment.request_id)
    )
    return rows


# Build the aggregate graph once, binding each page against its own snapshot.
_POSITIONS = _position_query()


def positions(db, ids):
    for row in db.execute(_POSITIONS, {"position_ids": list(ids)}):
        yield _report(row), row.captured_at


def reconcile(db, payment):
    return next(positions(db, [payment.request_id]))[0]


def _report(payment):
    balances = {a: int(getattr(payment, a) or 0) for a in ACCOUNTS}
    refund, matched = payment.refund or 0, payment.matched or 0
    tx = payment.amount
    expected = dict.fromkeys(ACCOUNTS, 0)
    state = payment.state
    amount = payment.amount_paise
    if state in ("pending", "unknown", "processing", "created"):
        expected["reserved"] = amount
    elif state == "captured":
        expected["captured"] = amount - refund
        expected["refunded"] = refund
    elif state == "mock":
        expected["mock"] = amount
    expected["available"] = -sum(expected.values())
    issues = []
    if tx is None or tx * 100 != amount:
        issues.append("transaction_amount_mismatch")
    if expected != balances or (matched and state != "captured") or refund > amount:
        issues.append("ledger_mismatch")
    if state == "unknown":
        issues.append("provider_lookup_required")
    if state == "captured" and not matched:
        issues.append("statement_missing")
    fulfillment = "not_applicable"
    if payment.receipt_id is not None:
        fulfillment = (
            "attested"
            if (
                state == "captured"
                and payment.order_id == payment.receipt_order
                and payment.merchant_id == payment.receipt_merchant
                and amount == payment.receipt_gross
            )
            else "mismatch"
        )
    elif state == "captured":
        if refund == amount and not (set(issues) - {"statement_missing"}):
            fulfillment = "fully_refunded"
        else:
            fulfillment = (
                "awaiting_receipt" if payment.merchant_id else "merchant_unbound"
            )
    return dict(
        fulfillment=fulfillment,
        request_id=payment.request_id,
        order_id=payment.order_id,
        state=state,
        currency="INR",
        gross_paise=amount,
        balances=balances,
        issues=issues,
        matched_lines=matched,
    )
