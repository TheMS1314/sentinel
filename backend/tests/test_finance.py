"""Ledger invariants using actual SQL triggers and the HTTP service."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch
import json

import pytest
from fastapi.testclient import TestClient
from app.api.main import app
from app.core.intelligence import processing_time
from app.core.payment_recovery import recover_stale_dispatches
from app.models.db import (
    Base,
    engine,
    SessionLocal,
    PaymentRecord,
    LedgerTransfer,
    SettlementLine,
    Incident,
)
from test_intelligence import make_policy, pending, uid

API = "/finance"
H = {"X-API-Key": "test-key-contracts"}


@pytest.fixture
def account():
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        p = make_policy(db)
        req, _ = pending(db, p)
        pay = db.get(PaymentRecord, req.request_id)
        yield db, pay, TestClient(app, headers=H)
        db.rollback()


def line(pay, **kw):
    return (
        dict(
            line_id=uid(),
            request_id=pay.request_id,
            order_id=pay.order_id,
            currency="INR",
            gross_paise=2929,
            refunded_paise=0,
        )
        | kw
    )


def capture(db, pay):
    pay.state = "captured"
    pay.order_id = "order_" + uid().replace("_", "")
    db.commit()


def report(c, pay):
    r = c.get(API + "/payments/" + pay.request_id)
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    return r.json()


@pytest.mark.parametrize(
    "state",
    [
        "expired",
        "cancelled",
        "failed",
        "mock",
        "captured",
        "created",
        "processing",
        "unknown",
    ],
)
def test_atomic_transitions(account, state):
    db, pay, c = account
    rid = pay.request_id
    pay.state = state
    db.flush()
    db.rollback()
    assert db.query(LedgerTransfer).filter_by(request_id=rid).count() == 1
    pay.state = state
    db.commit()
    result = report(c, pay)
    assert sum(result["balances"].values()) == 0
    assert not set(result["issues"]) - {"statement_missing", "provider_lookup_required"}
    if state in ("expired", "cancelled", "failed"):
        assert all(v == 0 for v in result["balances"].values())
    elif state in ("mock", "captured"):
        assert result["balances"][state] == 2929
    else:
        assert result["balances"]["reserved"] == 2929


def test_refunds_are_cumulative_and_idempotent(account):
    db, pay, c = account
    capture(db, pay)
    assert report(c, pay)["issues"] == ["statement_missing"]
    for total, delta in [(101, 101), (101, 0), (2929, 2828)]:
        data = line(pay, refunded_paise=total)
        result = c.post(API + "/statements", json=data)
        assert result.status_code == 200, result.text
        assert result.json()["refund_delta"] == delta
        assert c.post(API + "/statements", json=data).json() == result.json()
        assert (
            c.post(API + "/statements", json=data | dict(gross_paise=3000)).status_code
            == 409
        )
    audit = c.get(API + "/journal", params={"request_id": pay.request_id}).json()
    assert [r["kind"] for r in audit["items"]] == [
        "pending",
        "captured",
        "refund",
        "refund",
    ]
    assert [r["amount_paise"] for r in audit["items"]] == [2929, 2929, 101, 2828]
    assert (
        c.get(
            API + "/journal",
            params={"request_id": pay.request_id, "after": audit["items"][1]["id"]},
        ).json()["items"]
        == audit["items"][2:]
    )
    assert report(c, pay)["balances"]["refunded"] == 2929
    assert not report(c, pay)["issues"]
    assert pay.state == "captured"
    assert (
        c.post(API + "/statements", json=line(pay)).json()["status"]
        == "refund_regression"
    )


@pytest.mark.parametrize(
    "changes,status",
    [
        (dict(request_id="missing"), "missing_payment"),
        (dict(order_id="order_other"), "order_mismatch"),
        (dict(gross_paise=1), "amount_mismatch"),
        (dict(refunded_paise=2930), "excess_refund"),
    ],
)
def test_mismatch_is_quarantined(account, changes, status):
    db, pay, c = account
    capture(db, pay)
    body = line(pay, **changes)
    for _ in range(2):
        assert c.post(API + "/statements", json=body).json()["status"] == status
    assert db.query(Incident).filter_by(entity_id=body["line_id"]).count() == 1
    assert db.query(LedgerTransfer).filter_by(request_id=pay.request_id).count() == 2
    assert report(c, pay)["balances"]["captured"] == 2929


def test_concurrent_refund(account):
    db, pay, c = account
    capture(db, pay)
    body = line(pay, refunded_paise=400)

    def send(i):
        return (
            TestClient(app, headers=H)
            .post(API + "/statements", json=body | dict(line_id=uid()))
            .json()["refund_delta"]
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(send, range(8))) == 400
    assert report(c, pay)["balances"]["captured"] == 2529


def test_recovery_and_late_capture(account):
    db, pay, c = account
    pay.state = "processing"
    pay.updated_at = processing_time(db) - timedelta(hours=1)
    db.commit()
    recover_stale_dispatches(db)
    assert report(c, pay)["issues"] == ["provider_lookup_required"]
    ref = "order_" + uid()
    with patch(
        "app.core.razorpay_gateway.RazorpayGateway.reconcile",
        return_value=dict(order_id=ref, status="captured"),
    ):
        for _ in range(2):
            assert (
                c.post(
                    "/payments/" + pay.request_id + "/reconcile",
                    json=dict(order_id=ref),
                ).status_code
                == 200
            )
    assert report(c, pay)["balances"]["captured"] == 2929
    assert db.query(LedgerTransfer).filter_by(request_id=pay.request_id).count() == 2


def test_damaged_journal_blocks_refund(account):
    db, pay, c = account
    capture(db, pay)
    db.query(LedgerTransfer).filter_by(
        request_id=pay.request_id, kind="captured"
    ).delete()
    db.commit()
    assert "ledger_mismatch" in report(c, pay)["issues"]
    assert (
        c.post(API + "/statements", json=line(pay, refunded_paise=1)).json()["status"]
        == "integrity_error"
    )


def test_scope_and_validation(account, monkeypatch):
    db, pay, c = account
    capture(db, pay)
    for k, v in [
        ("gross_paise", True),
        ("refunded_paise", -1),
        ("currency", "USD"),
        ("gross_paise", 29.29),
    ]:
        assert c.post(API + "/statements", json=line(pay, **{k: v})).status_code == 422
    assert not db.query(SettlementLine).filter_by(request_id=pay.request_id).count()
    monkeypatch.setenv(
        "SENTINEL_CREDENTIALS",
        json.dumps(
            [dict(key="x" * 40, subject="other", role="owner", owner_id="other")]
        ),
    )
    other = TestClient(app, headers={"X-API-Key": "x" * 40})
    for path in [
        "/journal",
        "/statements",
        "/payments/" + pay.request_id,
        "/audit/" + pay.request_id,
    ]:
        assert other.get(API + path).status_code == 403
    assert other.post(API + "/statements", json=line(pay)).status_code == 403
    assert other.post(API + "/receipts", json=delivery(db, pay)).status_code == 403


def test_export_snapshot_and_database_guard(account):
    from sqlalchemy.exc import IntegrityError

    db, pay, c = account
    capture(db, pay)
    data = line(pay, refunded_paise=600)
    assert c.post(API + "/statements", json=data).json()["refund_delta"] == 600
    for changes in [
        dict(refund_delta=600),
        dict(order_id="order_wrong", refund_delta=0),
    ]:
        fields = (
            data
            | dict(
                line_id=uid(),
                status="matched",
                actor="test",
                created_at=processing_time(db),
            )
            | changes
        )
        fields.pop("currency")
        db.add(SettlementLine(**fields))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
    r = c.get(API + "/audit/" + pay.request_id)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    result = r.json()
    assert result["schema"] == "sentinel.audit.v1"
    assert result["position"] == report(c, pay)
    assert result["position"]["balances"]["captured"] == 2329
    assert len(result["transfers"]) == 3
    assert [x["line_id"] for x in result["statements"]] == [data["line_id"]]


def test_cancelled_cannot_be_resurrected(account):
    db, pay, c = account
    pay.state = "cancelled"
    db.commit()
    ref = "order_" + uid()
    with patch(
        "app.core.razorpay_gateway.RazorpayGateway.reconcile",
        return_value=dict(order_id=ref, status="captured"),
    ):
        assert (
            c.post(
                "/payments/" + pay.request_id + "/reconcile", json=dict(order_id=ref)
            ).status_code
            == 409
        )
    assert report(c, pay)["state"] == "cancelled"


def test_capture_event_requires_dispatch_and_posts_once(account, monkeypatch):
    import hmac

    db, pay, c = account
    pay.order_id = "order_" + uid()
    db.commit()
    entity = dict(amount=pay.amount_paise, order_id=pay.order_id, currency="INR")
    raw = json.dumps(
        dict(event="payment.captured", payload=dict(payment=dict(entity=entity)))
    ).encode()
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", "unit-test")
    headers = {
        "X-Razorpay-Signature": hmac.digest(b"unit-test", raw, "sha256").hex(),
        "X-Razorpay-Event-Id": uid(),
    }
    path = "/payments/webhook"
    assert c.post(path, content=raw, headers=headers).status_code == 409
    pay.state = "created"
    db.commit()
    rejected = raw.replace(b'"entity": {', b'"entity": {"captured": false, ')
    assert rejected != raw
    bad = dict(headers)
    bad["X-Razorpay-Signature"] = hmac.digest(b"unit-test", rejected, "sha256").hex()
    assert c.post(path, content=rejected, headers=bad).status_code == 422
    assert c.post(path, content=raw + b" ", headers=headers).status_code == 401
    for status in ["recorded", "duplicate"]:
        assert c.post(path, content=raw, headers=headers).json()["status"] == status
    assert report(c, pay)["balances"]["captured"] == 2929
    assert db.query(LedgerTransfer).filter_by(request_id=pay.request_id).count() == 2


@pytest.fixture
def single_scan_page(account, monkeypatch):
    # These tests assert global scan completion in one tick. Earlier modules
    # can leave more than PAGE_SIZE payments in the shared test database.
    from app.core import finance_scan
    from app.models.db import FinanceScan

    db, _, _ = account
    db.query(FinanceScan).delete()
    db.commit()
    monkeypatch.setattr(finance_scan, "PAGE_SIZE", db.query(PaymentRecord).count())


def test_overdue_statement_deduplicates_and_requires_human_resolution(
    account, monkeypatch, single_scan_page
):
    from app.core import finance_scan
    from app.models.db import AlertDelivery

    db, pay, c = account
    capture(db, pay)
    rid = pay.request_id
    when = processing_time(db) - timedelta(days=2)
    db.query(LedgerTransfer).filter_by(request_id=rid, kind="captured").update(
        {"created_at": when}
    )
    db.commit()
    cases = db.query(Incident).filter_by(entity_id=rid, kind="statement_overdue")
    monkeypatch.setattr(
        finance_scan,
        "processing_time",
        lambda _: when + timedelta(hours=24, seconds=-1),
    )
    finance_scan.scan(db)
    assert not cases.count()
    monkeypatch.setattr(
        finance_scan, "processing_time", lambda _: when + timedelta(hours=24)
    )

    def run(_):
        with SessionLocal() as replica:
            finance_scan.scan(replica)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(run, range(2)))
    case = cases.one()
    assert case.condition_active
    assert db.query(AlertDelivery).filter_by(incident_id=case.incident_id).count() == 1
    path = "/ops/incidents/" + case.incident_id
    action = dict(
        expected_version=case.version, state="resolved", reason="Evidence verified"
    )
    assert c.post(path, json=action).status_code == 409
    assert c.post(API + "/statements", json=line(pay)).json()["status"] == "matched"
    finance_scan.scan(db)
    db.refresh(case)
    assert case.state == "open" and not case.condition_active
    assert c.post(path, json=action).status_code == 200
    assert report(c, pay)["balances"]["captured"] == 2929


def test_scan_rolls_back_alert_and_progress_together(
    account, monkeypatch, single_scan_page
):
    from app.core import finance_scan
    from app.models.db import FinanceScan

    db, pay, c = account
    rid = pay.request_id
    db.query(FinanceScan).delete()
    db.query(LedgerTransfer).filter_by(request_id=rid).delete()
    db.commit()
    original = finance_scan.open_incident

    def fail(*args):
        original(*args)
        raise RuntimeError("interrupted page")

    with monkeypatch.context() as m:
        m.setattr(finance_scan, "open_incident", fail)
        with pytest.raises(RuntimeError, match="interrupted page"):
            finance_scan.scan(db)
    assert finance_scan.status(db) is None
    cases = db.query(Incident).filter_by(entity_id=rid, kind="ledger_integrity")
    assert not cases.count()
    finance_scan.scan(db)
    assert cases.one().severity == "critical"
    summary = c.get("/ops/summary").json()["finance_scan"]
    assert summary["flagged"] >= 1 and not summary["in_progress"]
    assert rid not in json.dumps(summary)
    assert report(c, pay)["issues"] == ["ledger_mismatch"]


def test_scan_resumes_across_sessions_and_bounds_each_pass(account, monkeypatch):
    from app.core import finance_scan
    from app.models.db import FinanceScan

    db, pay, c = account
    for _ in range(3):
        pending(db, make_policy(db))
    db.query(FinanceScan).delete()
    db.commit()
    ids = [
        r[0]
        for r in db.query(PaymentRecord.request_id).order_by(PaymentRecord.request_id)
    ]
    monkeypatch.setattr(finance_scan, "PAGE_SIZE", len(ids) - 1)
    finance_scan.scan(db)
    checkpoint = db.get(FinanceScan, 1)
    assert checkpoint.after_id == ids[-2] and checkpoint.through_id == ids[-1]
    assert checkpoint.checked == len(ids) - 1
    with SessionLocal() as worker:
        finance_scan.scan(worker)
    db.expire_all()
    result = finance_scan.status(db)
    assert result["completed_at"] and not result["in_progress"]
    assert result["checked"] == len(ids)
    future = processing_time(db) + timedelta(hours=25)
    monkeypatch.setattr(finance_scan, "processing_time", lambda _: future)
    late = finance_scan.status(db)
    assert late["stalled"] and late["overdue"]
    finance_scan.scan(db)
    assert finance_scan.status(db)["in_progress"]


def delivery(db, pay):
    from app.models.db import TransactionRecord
    from hashlib import sha256

    tx = db.query(TransactionRecord).filter_by(request_id=pay.request_id).one()
    tx.merchant_id = "mid_" + uid()
    capture(db, pay)
    return dict(
        receipt_id=uid(),
        request_id=pay.request_id,
        merchant_id=tx.merchant_id,
        order_id=pay.order_id,
        currency="INR",
        gross_paise=2929,
        outcome="delivered",
        evidence_sha256=sha256(uid().encode()).hexdigest(),
    )


def test_receipt_is_independent_and_clears_only_delivery(account, single_scan_page):
    from app.models.db import FinanceScan
    from app.core.finance_scan import scan

    db, pay, c = account
    db.query(FinanceScan).delete()
    body = delivery(db, pay)
    rid = pay.request_id
    db.query(LedgerTransfer).filter_by(request_id=rid, kind="captured").update(
        {"created_at": processing_time(db) - timedelta(days=2)}
    )
    db.commit()
    scan(db)
    cases = db.query(Incident).filter_by(entity_id=rid, condition_active=True)
    assert {r.kind for r in cases} == {"delivery_overdue", "statement_overdue"}
    before = report(c, pay)
    assert before["fulfillment"] == "awaiting_receipt"
    response = c.post(API + "/receipts", json=body)
    assert (
        response.status_code == 200 and response.headers["cache-control"] == "no-store"
    )
    assert c.post(API + "/receipts", json=body).json() == response.json()
    assert (
        c.post(API + "/receipts", json=body | dict(receipt_id=uid())).status_code == 409
    )
    scan(db)
    assert {r.kind for r in cases} == {"statement_overdue"}
    audit = c.get(API + "/audit/" + rid).json()
    assert audit["receipt"] == response.json()
    assert audit["position"] == before | dict(fulfillment="attested")
    assert len(audit["transfers"]) == 2
    assert (
        c.post(API + "/statements", json=line(pay, refunded_paise=2929)).json()[
            "status"
        ]
        == "matched"
    )
    assert report(c, pay)["fulfillment"] == "attested"


def test_receipt_validation_and_refund(account):
    db, pay, c = account
    body = delivery(db, pay)
    for key, value, code in [
        ("gross_paise", 1, 409),
        ("gross_paise", 29.29, 422),
        ("order_id", "order_wrong", 409),
        ("merchant_id", "other", 409),
        ("currency", "USD", 422),
        ("outcome", "partial", 422),
        ("evidence_sha256", "bad", 422),
        ("actor", "invented", 422),
    ]:
        assert c.post(API + "/receipts", json=body | {key: value}).status_code == code
    assert c.get(API + "/audit/" + pay.request_id).json()["receipt"] is None
    assert (
        c.post(API + "/statements", json=line(pay, refunded_paise=2929)).json()[
            "status"
        ]
        == "matched"
    )
    assert report(c, pay)["fulfillment"] == "fully_refunded"
    assert c.post(API + "/receipts", json=body).status_code == 409


def test_duplicate_evidence_cannot_cover_two_orders(account):
    db, pay, c = account
    a = delivery(db, pay)
    req, _ = pending(db, make_policy(db))
    b = delivery(db, db.get(PaymentRecord, req.request_id))
    b["evidence_sha256"] = a["evidence_sha256"]

    def post(body):
        return TestClient(app, headers=H).post(API + "/receipts", json=body).status_code

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(post, [a, b])) == [200, 409]


def test_unbound_and_uncaptured_receipts_rejected(account):
    db, pay, c = account
    capture(db, pay)
    assert report(c, pay)["fulfillment"] == "merchant_unbound"
    body = delivery(db, pay)
    pay.state = "created"
    db.commit()
    assert c.post(API + "/receipts", json=body).status_code == 409
    assert TestClient(app).post(API + "/receipts", json=body).status_code == 401


def test_receipt_disagreement_surfaces_in_audit_and_monitor(account, single_scan_page):
    from app.core.finance_scan import scan
    from app.models.db import DeliveryReceipt, FinanceScan

    db, pay, c = account
    db.query(FinanceScan).delete()
    body = delivery(db, pay)
    assert c.post(API + "/receipts", json=body).status_code == 200
    # Simulate corruption with the test database owner, outside runtime permissions.
    db.get(DeliveryReceipt, pay.request_id).merchant_id = "different"
    db.commit()
    scan(db)
    assert report(c, pay)["fulfillment"] == "mismatch"
    assert (
        db.query(Incident)
        .filter_by(kind="receipt_mismatch", entity_id=pay.request_id)
        .one()
        .severity
        == "critical"
    )
