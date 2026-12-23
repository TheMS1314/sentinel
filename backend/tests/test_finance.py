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
    for status in ["recorded", "duplicate"]:
        assert c.post(path, content=raw, headers=headers).json()["status"] == status
    assert report(c, pay)["balances"]["captured"] == 2929
    assert db.query(LedgerTransfer).filter_by(request_id=pay.request_id).count() == 2
