"""Check the optimized velocity count against the authoritative attempt rows."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.core.audit_logger import AuditLogger
from app.models.db import Base, SessionLocal, TransactionRecord, engine
from app.models.policy import VelocityLimit


@pytest.fixture
def session():
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        yield db
        db.rollback()


def attempt(agent, stamp):
    # No payment is needed. Even a rejected attempt contributes to velocity.
    return TransactionRecord(
        agent_id=agent,
        request_id=uuid4().hex,
        amount=1,
        merchant_name="Market",
        merchant_category="food",
        stated_intent="test",
        requested_at_hour=stamp.hour,
        requested_at_iso=stamp.isoformat(),
    )


def compare(db, agent, cutoff, minutes):
    expected = db.scalar(
        select(func.count())
        .select_from(TransactionRecord)
        .where(
            TransactionRecord.agent_id == agent,
            TransactionRecord.requested_at_iso.between(
                (cutoff - timedelta(minutes=minutes)).isoformat(), cutoff.isoformat()
            ),
        )
    )
    _, count, _ = AuditLogger(db).evaluation_totals(
        SimpleNamespace(agent_id=agent, requested_at_iso=cutoff.isoformat()),
        SimpleNamespace(velocity=VelocityLimit(100000, minutes)),
    )
    assert count == expected
    return count


@pytest.mark.parametrize("minutes", [1, 2, 1440, 43200])
def test_endpoint_ties_future_attempts_and_rollback(session, minutes):
    agent = uuid4().hex
    end = datetime(2027, 1, 1, 0, 0, 15, 123456, tzinfo=timezone.utc)
    start = end - timedelta(minutes=minutes)
    tick = timedelta(microseconds=1)
    stamps = [
        start - tick,
        start,
        start,
        start + tick,
        end - tick,
        end,
        end,
        end + tick,
        end + timedelta(seconds=45),
        end + timedelta(minutes=1),
    ]
    rows = [attempt(agent, t) for t in stamps]
    session.add_all(rows + [attempt(uuid4().hex, end)])
    session.flush()
    assert compare(session, agent, end, minutes) == 6
    with session.begin_nested() as savepoint:
        rows[7].requested_at_iso = end.isoformat()
        session.flush()
        assert compare(session, agent, end, minutes) == 7
        session.delete(rows[1])
        session.flush()
        assert compare(session, agent, end, minutes) == 6
        savepoint.rollback()
    assert compare(session, agent, end, minutes) == 6
    for t in stamps:
        compare(session, agent, t, minutes)


def test_exact_minute_dense_tail_and_historical_cutoffs(session):
    agent = uuid4().hex
    start = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)
    stamps = [start + timedelta(milliseconds=i * 100) for i in range(610)]
    session.add_all([attempt(agent, t) for t in stamps])
    session.flush()
    for i in (0, 1, 299, 599, 600, 609):
        assert compare(session, agent, stamps[i], 1) == min(i + 1, 601)


def test_final_representable_minute(session):
    agent = uuid4().hex
    end = datetime.max.replace(tzinfo=timezone.utc)
    session.add(attempt(agent, end))
    session.flush()
    assert compare(session, agent, end, 1) == 1
