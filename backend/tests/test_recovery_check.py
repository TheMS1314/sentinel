"""Offline verification must never start workers, dispatch, or bless incomplete input."""

import io
import json
import sys
from unittest.mock import Mock

import pytest

from app.ops import recovery
from app.models.db import SessionLocal


def test_pause_required_before_database_access(monkeypatch):
    monkeypatch.setenv("SENTINEL_DISPATCH_PAUSED", "0")
    db = Mock()
    with pytest.raises(RuntimeError, match="pause"):
        recovery.inspect_snapshot(db)
    assert not db.mock_calls


def test_no_reusing_live_transaction(monkeypatch):
    monkeypatch.setenv("SENTINEL_DISPATCH_PAUSED", "1")
    db = Mock()
    db.in_transaction.return_value = True
    with pytest.raises(RuntimeError, match="fresh"):
        recovery.inspect_snapshot(db)
    db.execute.assert_not_called()


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"null",
        b'{"baseline":null}',
        b'{"baseline":{"format":"unknown"}}',
        b"x" * 65537,
    ],
)
def test_reject_invalid_reference_before_query(monkeypatch, raw, capsys):
    monkeypatch.setattr(sys, "argv", ["recovery", "verify"])
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
    called = Mock()
    monkeypatch.setattr(recovery, "inspect_snapshot", called)
    assert recovery.main() == 1
    called.assert_not_called()
    result = capsys.readouterr()
    assert not result.out and "incomplete" in result.err


@pytest.mark.parametrize(
    "errors,review,code",
    [
        ({}, {}, 0),
        ({}, {"unknown": 1}, 2),
        ({"inventory_mismatch": 1}, {"pending": 1}, 1),
    ],
)
def test_machine_exit_status(monkeypatch, errors, review, code, capsys):
    monkeypatch.setattr(sys, "argv", ["recovery", "verify"])
    data = json.dumps({"baseline": {"format": recovery.FORMAT}}).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    monkeypatch.setattr(
        recovery, "inspect_snapshot", lambda *_: dict(errors=errors, review=review)
    )
    assert recovery.main() == code
    assert json.loads(capsys.readouterr().out)["errors"] == errors


def test_redacts_failure(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["recovery", "baseline"])
    monkeypatch.setattr(
        recovery, "inspect_snapshot", Mock(side_effect=RuntimeError("private-data"))
    )
    assert recovery.main() == 1
    output = capsys.readouterr()
    assert not output.out and "private-data" not in output.err


def test_readonly_inventory_and_findings(monkeypatch):
    from app.models.db import Base, engine, PaymentRecord, LedgerTransfer
    from test_intelligence import pending, make_policy

    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL snapshot functions")
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        req, _ = pending(db, make_policy(db))
        rid = req.request_id
        before = recovery.inventory(db)
        errors, review = recovery.findings(db)
        assert review["pending"] >= 1
        assert rid not in json.dumps(before)
        assert db.get(PaymentRecord, rid).state == "pending"
        assert recovery.inventory(db) == before
        db.query(LedgerTransfer).filter_by(request_id=rid).delete()
        assert recovery.inventory(db) != before
        assert (
            recovery.findings(db)[0]["ledger_mismatch"] == errors["ledger_mismatch"] + 1
        )
        db.rollback()
        assert recovery.inventory(db) == before


def test_recovery_detects_exposure_drift():
    from sqlalchemy import text
    from app.models.db import Base, engine
    from test_intelligence import pending, make_policy

    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL payment projection")
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        policy = make_policy(db)
        pending(db, policy)
        before = recovery.findings(db)[0]["exposure_mismatch"]
        db.execute(
            text(
                "UPDATE payment_exposure SET amount_paise=amount_paise+1 WHERE agent_id=:agent"
            ),
            {"agent": policy.agent_id},
        )
        assert recovery.findings(db)[0]["exposure_mismatch"] == before + 1
        db.rollback()
