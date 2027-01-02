"""The PostgreSQL risk read must match payment truth in the same snapshot."""

from datetime import datetime, timedelta, timezone
from random import Random
from uuid import uuid4

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError

from app.core.audit_logger import AuditLogger
from app.core.risk_score import RiskScorer
from app.models.db import (
    Base,
    PaymentRecord,
    SessionLocal,
    TransactionRecord,
    engine,
    risk_observations,
)
from app.models.policy import TransactionRequest

NOW = datetime(2026, 11, 17, 14, 30, tzinfo=timezone.utc)
PG = pytest.mark.skipif(
    engine.dialect.name != "postgresql", reason="PostgreSQL projection"
)


@pytest.fixture
def session():
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        yield db
        db.rollback()


def purchase(
    agent, stamp=NOW, amount=12.34, merchant="Corner Market", category="grocery"
):
    return TransactionRequest(
        request_id=uuid4().hex,
        agent_id=agent,
        merchant_name=merchant,
        merchant_category=category,
        amount=amount,
        requested_at_hour=stamp.hour,
        requested_at_iso=stamp.isoformat(),
        stated_intent="Private purchase purpose",
        raw_agent_goal="Private goal",
    )


def issue(db, req, state):
    db.add(TransactionRecord(**vars(req)))
    db.flush()
    payment = PaymentRecord(
        request_id=req.request_id, state=state, amount_paise=round(req.amount * 100)
    )
    db.add(payment)
    db.flush()
    return payment


def test_bounded_history_and_scores_match_source_at_many_cutoffs(session):
    rng = Random(50)
    agent, other = uuid4().hex, uuid4().hex
    states = [
        "mock",
        "captured",
        "created",
        "pending",
        "processing",
        "failed",
        "unknown",
        "expired",
        "cancelled",
    ]
    payments = []
    for i in range(1000):
        # Includes tied timestamps across the limit, another agent, future
        # requests, blocked transactions without payments and sparse successes.
        req = purchase(
            other if i % 11 == 0 else agent,
            NOW + timedelta(minutes=i // 7 - 130),
            (100 + i) / 100,
            rng.choice(["Cafe", "ＣＡＦＥ", "Fruit   stall", "A & B"]),
            rng.choice(["grocery", "food"]),
        )
        session.add(TransactionRecord(**vars(req)))
        if i % 13:
            payments.append(
                PaymentRecord(
                    request_id=req.request_id,
                    state=rng.choice(states),
                    amount_paise=100 + i,
                )
            )
    session.flush()
    session.add_all(payments)
    session.flush()
    audit = AuditLogger(session)
    scorer = RiskScorer()
    for minutes in [-150, -129, -125, -100, -34, 0, 5, 20]:
        before = NOW + timedelta(minutes=minutes)
        source = audit.approved_history(agent, before, True)
        compact = audit.risk_history(agent, before)
        assert len(compact) == len(source) <= 200
        assert [tuple(row.request) for row in compact] == [
            (r.amount, r.requested_at_hour, r.merchant_name, r.merchant_category)
            for r in (item.request for item in source)
        ]
        for merchant in ["cafe", "Fruit stall", "Unseen"]:
            probe = purchase(agent, before, merchant=merchant)
            assert scorer.evaluate(compact, probe) == scorer.evaluate(source, probe)
    assert len(compact) == 200


def test_tied_purchases_use_newest_transaction_id_at_limit(session):
    agent = uuid4().hex
    reqs = [purchase(agent, merchant=str(i)) for i in range(205)]
    session.add_all([TransactionRecord(**vars(req)) for req in reqs])
    session.flush()
    session.add_all(
        [
            PaymentRecord(request_id=req.request_id, state="mock", amount_paise=1234)
            for req in reversed(reqs)
        ]
    )
    session.flush()
    actual = AuditLogger(session).risk_history(agent, NOW)
    assert [item.request.merchant_name for item in actual] == [
        str(i) for i in range(204, 4, -1)
    ]


@PG
def test_transition_delete_and_rollback_visibility(session):
    agent = uuid4().hex
    req = purchase(agent)
    payment = issue(session, req, "pending")
    audit = AuditLogger(session)
    assert not audit.risk_history(agent, NOW)
    with session.begin_nested() as nested:
        for state in (
            "processing",
            "unknown",
            "created",
            "captured",
            "captured",
            "failed",
            "mock",
            "cancelled",
            "created",
        ):
            payment.state = state
            session.flush()
            assert len(audit.risk_history(agent, NOW)) == int(
                state in {"created", "captured", "mock"}
            )
        session.delete(payment)
        session.flush()
        assert not audit.risk_history(agent, NOW)
        nested.rollback()
    assert session.get(PaymentRecord, req.request_id).state == "pending"
    assert not audit.risk_history(agent, NOW)


@PG
def test_payment_cannot_leave_a_missing_observation_silently(session):
    agent = uuid4().hex
    payment = issue(session, purchase(agent), "created")
    session.execute(
        risk_observations.delete().where(risk_observations.c.agent_id == agent)
    )
    with pytest.raises(IntegrityError, match="Missing prior behavioral observation"):
        with session.begin_nested():
            payment.state = "failed"
            session.flush()
    assert session.get(PaymentRecord, payment.request_id).state == "created"


@PG
def test_service_uses_one_projection_read_while_reader_uses_source(session):
    agent = uuid4().hex
    issue(session, purchase(agent), "created")
    statements = []
    conn = session.connection()

    def collect(conn, cursor, statement, *args):
        statements.append(statement.lower())

    event.listen(conn, "before_cursor_execute", collect)
    try:
        audit = AuditLogger(session)
        approved = audit.risk_history(agent, NOW)
        assert len(approved) == len(statements) == 1
        assert "from risk_observations" in statements[0]
        assert "join" not in statements[0]
        assert (
            "stated_intent" not in statements[0]
            and "raw_agent_goal" not in statements[0]
        )
        # Force the source path independently of the test DB owner's RLS bypass.
        from app.core.auth import Principal

        session.info["reader"] = Principal("reader", "agent", agent_ids=(agent,))
        assert audit.risk_history(agent, NOW) == approved
        assert (
            "join payments" in statements[-1]
            and "risk_observations" not in statements[-1]
        )
    finally:
        session.info.pop("reader", None)
        event.remove(conn, "before_cursor_execute", collect)


@PG
def test_recovery_detects_missing_extra_and_changed_history(session):
    from app.ops.recovery import findings

    agent = uuid4().hex
    issue(session, purchase(agent), "created")
    issue(session, purchase(agent), "mock")
    issue(session, purchase(agent), "pending")
    baseline = findings(session)[0]["risk_history_mismatch"]
    ids = session.scalars(
        select(TransactionRecord.id)
        .where(TransactionRecord.agent_id == agent)
        .order_by(TransactionRecord.id)
    ).all()
    session.execute(
        risk_observations.delete().where(risk_observations.c.transaction_id == ids[0])
    )
    session.execute(
        risk_observations.update()
        .where(risk_observations.c.transaction_id == ids[1])
        .values(merchant_category="incorrect")
    )
    session.execute(
        text("""
        INSERT INTO risk_observations(transaction_id,agent_id,requested_at_iso,amount,requested_at_hour,merchant_name,merchant_category)
        SELECT id,agent_id,requested_at_iso,amount,requested_at_hour,merchant_name,merchant_category FROM transactions WHERE id=:id
        """),
        {"id": ids[2]},
    )
    assert findings(session)[0]["risk_history_mismatch"] == baseline + 3


@pytest.mark.parametrize("recurring", [True, False])
def test_local_observation_reuse_preserves_scores_order_and_cutoff(recurring):
    from decimal import Decimal
    from app.core.audit_logger import _ApprovedObservation, _RiskRequest, _observations

    base = (Decimal("12.34"), 14, "Market", "food")
    changed = (Decimal("12.35"), 14, "Market", "food")
    values = [
        base,
        base if recurring else changed,
        base,
        base,
        changed,
        (base[0], 13, "Market", "food"),
        (base[0], 13, "market", "food"),
        (base[0], 13, "market", "other"),
    ] + [base] * 192
    rows = [
        (*v, (NOW - timedelta(seconds=i)).isoformat()) for i, v in enumerate(values)
    ]
    future = (*base, (NOW + timedelta(seconds=1)).isoformat())
    rows.insert(1, future)
    rows.append(future)
    history = _observations(iter(rows), NOW)
    expected = [
        _ApprovedObservation(_RiskRequest(float(v), h, m, c)) for v, h, m, c in values
    ]
    assert history == expected
    if recurring:
        assert history[0] is history[1]
        assert history[0] is not _observations(rows, NOW)[0]
    scorer = RiskScorer()
    probe = purchase("agent", amount=50)
    assert scorer.evaluate(history, probe) == scorer.evaluate(expected, probe)
    with pytest.raises(ValueError):
        _observations(rows + [(*base, "invalid")], NOW)


@PG
def test_projected_floats_match_exact_payment_source(session):
    from decimal import Decimal

    agent = uuid4().hex
    amounts = [
        Decimal("0.01"),
        Decimal("0.10"),
        Decimal("19.99"),
        Decimal("123456789.23"),
        Decimal("999999999999.98"),
        Decimal("999999999999.99"),
    ]
    for i, amount in enumerate(amounts):
        issue(session, purchase(agent, NOW - timedelta(seconds=i), amount), "mock")
    history = AuditLogger(session).risk_history(agent, NOW)
    assert [item.request.amount for item in history] == list(map(float, amounts))
    assert (
        session.scalars(
            select(TransactionRecord.amount)
            .where(TransactionRecord.agent_id == agent)
            .order_by(TransactionRecord.id)
        ).all()
        == amounts
    )
