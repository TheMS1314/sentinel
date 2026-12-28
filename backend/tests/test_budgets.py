"""Exercise the real authorization path against one shared payment ledger."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import sleep

from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from unittest.mock import Mock

import pytest
from app.api.budgets import Publication
from app.core.budgets import totals, month_now
from app.core.orchestrator import ConflictError, SentinelOrchestrator
from app.models.db import (
    Base,
    engine,
    SessionLocal,
    Organization,
    Team,
    BudgetPlan,
    PaymentRecord,
    DecisionRecord,
    PolicyRecord,
)
from test_intelligence import make_policy, request, uid
from test_organizations import create, issue
from test_organizations import registry as registry


@pytest.fixture
def estate():
    Base.metadata.create_all(engine)
    org = "org_" + uid()
    teams = ["orgteam:" + uid() for _ in range(3)]
    with SessionLocal() as db:
        db.add(Organization(organization_id=org, name=org, created_by="tester"))
        db.flush()
        for team in teams:
            db.add(
                Team(team_id=team, name=team, organization_id=org, created_by="tester")
            )
        db.commit()
        policies = [make_policy(db, team) for team in [teams[0], *teams]]
        try:
            yield db, org, teams, policies
        finally:
            db.rollback()
            db.query(BudgetPlan).filter_by(organization_id=org).delete()
            db.query(Team).filter_by(organization_id=org).delete()
            db.query(Organization).filter_by(organization_id=org).delete()
            db.commit()


def limits(t, organization=100000, department=100000, team=100000, agent=100000):
    return dict(
        organization=organization,
        departments={"data": department, **({"cloud": 100000} if len(t) > 2 else {})},
        teams={
            key: dict(
                department="cloud" if i == 2 else "data", limit=team, per_agent=agent
            )
            for i, key in enumerate(t)
        },
    )


def plan(estate, **kwargs):
    db, org, teams, _ = estate
    data = limits(teams, **kwargs)
    db.add(BudgetPlan(organization_id=org, version=1, published_by="test", limits=data))
    db.commit()
    return data


def evaluator(db):
    worker = SentinelOrchestrator(db)
    worker.dispatch_payment = Mock()
    return worker


@pytest.mark.parametrize(
    "level,index", [("organization", 3), ("department", 2), ("team", 1), ("agent", 0)]
)
def test_shared_exact_paise_and_replay(estate, level, index):
    db, org, teams, p = estate
    config = plan(estate, **{level: 50000})
    w = evaluator(db)
    req = request(p[0], amount=499.99)
    assert w.evaluate_transaction(p[0], req).verdict == "APPROVE"
    assert w.evaluate_transaction(p[0], req).verdict == "APPROVE"
    assert (
        w.evaluate_transaction(p[index], request(p[index], amount=0.01)).verdict
        == "APPROVE"
    )
    denied = w.evaluate_transaction(p[index], request(p[index], amount=0.01))
    assert denied.verdict == "BLOCK" and "budget_" + level in denied.checked_rules
    assert db.get(PaymentRecord, denied.request_id) is None
    assert totals(db, org, month_now(db), config["teams"])["organization"] == 50000


def test_unassigned_hold_and_rereview(estate):
    db, _, _, p = estate
    w = evaluator(db)
    hold = w.evaluate_transaction(p[0], request(p[0], amount=400))
    assert hold.verdict == "HOLD" and "budget_unassigned" in hold.checked_rules
    with pytest.raises(ConflictError, match="assigned"):
        w.resolve_hold(hold.request_id, "APPROVE")
    plan(estate, organization=50000)
    other = w.evaluate_transaction(p[3], request(p[3], amount=200))
    assert other.verdict == "APPROVE"
    with pytest.raises(ConflictError, match="organization"):
        w.resolve_hold(hold.request_id, "APPROVE")
    assert (
        db.query(DecisionRecord)
        .filter_by(request_id=hold.request_id)
        .one()
        .human_override
        is None
    )
    assert db.get(PaymentRecord, hold.request_id) is None
    db.get(PaymentRecord, other.request_id).state = "cancelled"
    db.commit()
    w.resolve_hold(hold.request_id, "APPROVE")
    assert db.get(PaymentRecord, hold.request_id).amount_paise == 40000


@pytest.mark.parametrize(
    "state,carry,current",
    [
        ("pending", 1, 1),
        ("processing", 1, 1),
        ("unknown", 1, 1),
        ("created", 1, 1),
        ("captured", 0, 1),
        ("mock", 0, 1),
        ("cancelled", 0, 0),
        ("failed", 0, 0),
        ("expired", 0, 0),
    ],
)
def test_rollover_and_policy_revision(estate, state, carry, current):
    db, org, teams, p = estate
    config = plan(estate)
    d = evaluator(db).evaluate_transaction(p[0], request(p[0], amount=50))
    payment = db.get(PaymentRecord, d.request_id)
    payment.state = state
    payment.budget_day = "2026-12-31"
    db.add(
        PolicyRecord(
            agent_id=p[0].agent_id,
            owner_human_id=teams[0],
            policy_id=uid(),
            version=2,
            active=False,
            policy_json={},
        )
    )
    # Keep synthetic processing rows invisible to later payment-recovery tests.
    # The estate fixture rolls back these temporary changes on teardown.
    db.flush()
    assert totals(db, org, "2026-12", config["teams"])["organization"] == 5000 * current
    assert totals(db, org, "2027-01", config["teams"])["organization"] == 5000 * carry
    for month in ("2026-12", "2027-01"):
        assert totals(db, org, month, config["teams"], projected=True) == totals(
            db, org, month, config["teams"]
        )


def test_concurrent_agents_compete_for_last_reservation(estate):
    db, org, teams, p = estate
    config = plan(estate, organization=50000)
    start = Barrier(len(p))

    def compete(policy):
        with SessionLocal() as session:
            w = evaluator(session)
            start.wait(timeout=10)
            return w.evaluate_transaction(policy, request(policy, amount=500)).verdict

    with ThreadPoolExecutor(max_workers=len(p)) as pool:
        assert sorted(pool.map(compete, p)) == ["APPROVE", "BLOCK", "BLOCK", "BLOCK"]
    assert totals(db, org, month_now(db), config["teams"])["organization"] == 50000


def test_service_api_versions_and_privileges(request):
    c, h = request.getfixturevalue("registry")
    org = create(c, h, "/organizations", dict(name="Budget pilot"))["organization_id"]
    url = "/organizations/" + org
    team = create(c, h, url + "/teams", dict(name="Finance"))["team_id"]
    owner = issue(c, h, "finance-owner", "owner", team)
    url += "/budget"
    first = dict(expected_version=0, **limits([team]))
    assert c.get(url, headers=owner).status_code == 403
    create(c, owner, url, first, 403)
    assert c.get(url, headers=h).json()["version"] == 0
    create(c, h, url, dict(first, teams=limits(["foreign"])["teams"]), 422)
    try:
        saved = create(c, h, url, first, 200)
        assert saved["version"] == 1 and saved["committed"]["organization"] == 0
        create(c, h, url, first, 409)
        second = dict(first, expected_version=1, organization=0)
        assert create(c, h, url, second, 200)["version"] == 2
        first["teams"][team]["department"] = "cloud"
        create(
            c, h, url, dict(first, expected_version=2, departments={"cloud": 1000}), 409
        )
    finally:
        with SessionLocal() as db:
            db.query(BudgetPlan).filter_by(organization_id=org).delete()
            db.commit()


@pytest.mark.parametrize("value", [True, -1, 1.5, "100", 1000000000001])
def test_invalid_money(value):
    with pytest.raises(ValueError):
        Publication(expected_version=0, **limits(["a", "b", "c"], organization=value))


def test_burst_cannot_overdraw_or_cross_organizations(estate):
    db, org, teams, policies = estate
    data = plan(estate, organization=50000)

    def evaluate(i):
        p = policies[i % len(policies)]
        purchase = request(p, amount=500)
        # The API maps DB contention to 503 with Retry-After: 1. Exercise the
        # same purchase ID on redelivery, only after confirmed lock rollback.
        for attempt in range(3):
            with SessionLocal() as session:
                try:
                    return evaluator(session).evaluate_transaction(p, purchase).verdict
                except OperationalError as exc:
                    if getattr(exc.orig, "pgcode", None) != "55P03" or attempt == 2:
                        raise
                    assert not session.in_transaction()
            sleep(1)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(evaluate, range(100)))
    assert results.count("APPROVE") == 1
    assert totals(db, org, month_now(db), data["teams"])["organization"] == 50000
    assert totals(db, "missing", month_now(db), data["teams"])["organization"] == 0


def test_simulation_and_rollback_do_not_reserve(estate):
    from sqlalchemy import event
    from app.models.db import IntelligenceAssessment, LedgerTransfer, TransactionRecord

    db, org, teams, policies = estate
    data = plan(estate, organization=50000)
    p = policies[0]
    w = evaluator(db)
    assert (
        w.evaluate_transaction(p, request(p, amount=500), execute_payment=False).verdict
        == "APPROVE"
    )
    attempt = request(p, amount=500)
    records = (
        TransactionRecord,
        DecisionRecord,
        IntelligenceAssessment,
        PaymentRecord,
        LedgerTransfer,
    )

    def fail_before_commit(session):
        session.flush()
        for model in records:
            assert (
                session.query(model).filter_by(request_id=attempt.request_id).count()
                == 1
            )
        raise RuntimeError("test rollback")

    event.listen(db, "before_commit", fail_before_commit)
    try:
        with pytest.raises(RuntimeError, match="test rollback"):
            w.evaluate_transaction(p, attempt)
    finally:
        event.remove(db, "before_commit", fail_before_commit)
    for model in records:
        assert not db.query(model).filter_by(request_id=attempt.request_id).count()
    w.dispatch_payment.assert_not_called()
    assert totals(db, org, month_now(db), data["teams"])["organization"] == 0
    assert w.evaluate_transaction(p, request(p, amount=500)).verdict == "APPROVE"


def test_clock_rollover_while_waiting_for_shared_lock(estate, monkeypatch):
    from datetime import timedelta
    from app.core import budgets

    db, _, _, policies = estate
    plan(estate)
    clock = budgets.processing_time
    monkeypatch.setattr(
        budgets, "processing_time", lambda db: clock(db) + timedelta(hours=1)
    )
    worker = evaluator(db)
    policy = policies[0]
    held = worker.evaluate_transaction(policy, request(policy, amount=100))
    assert held.verdict == "HOLD" and "budget_clock" in held.checked_rules
    with pytest.raises(ConflictError, match="UTC hour"):
        worker.resolve_hold(held.request_id, "APPROVE")
    assert db.get(PaymentRecord, held.request_id) is None
    worker.dispatch_payment.assert_not_called()


@pytest.mark.skipif(
    engine.dialect.name != "postgresql", reason="PostgreSQL advisory locks"
)
def test_lock_timeout_rolls_back_before_same_id_redelivery(estate):
    from app.core.locking import agent_transaction

    db, org, teams, policies = estate
    config = plan(estate, organization=50000)
    p = policies[0]
    order = request(p, amount=500)
    with SessionLocal() as contender:
        worker = evaluator(contender)
        with agent_transaction(db, p.agent_id):
            contender.execute(text("SET LOCAL lock_timeout = '100ms'"))
            with pytest.raises(OperationalError) as failure:
                worker.evaluate_transaction(p, order)
            assert failure.value.orig.pgcode == "55P03"
            assert not contender.in_transaction()
            worker.dispatch_payment.assert_not_called()
            assert db.get(PaymentRecord, order.request_id) is None
            assert (
                not db.query(DecisionRecord)
                .filter_by(request_id=order.request_id)
                .count()
            )
        assert worker.evaluate_transaction(p, order).verdict == "APPROVE"
        assert worker.evaluate_transaction(p, order).verdict == "APPROVE"
    assert totals(db, org, month_now(db), config["teams"])["organization"] == 50000


def test_exposure_lifecycle(estate):
    from app.core.audit_logger import AuditLogger

    db, org, _, policies = estate
    teams = plan(estate)["teams"]
    policy = policies[0]
    worker = evaluator(db)
    for amount in (2.29, 3.51):
        d = worker.evaluate_transaction(policy, request(policy, amount=amount))
        assert d.verdict == "APPROVE"
    audit = AuditLogger(db)
    payment = db.get(PaymentRecord, d.request_id)
    day = payment.budget_day

    def check(expected):
        db.flush()
        _, committed, _ = audit.evaluation_context(request(policy), policy)
        assert committed == expected == audit.budget_totals(policy.agent_id, day)[0]
        assert totals(db, org, day[:7], teams, projected=True) == totals(
            db, org, day[:7], teams
        )

    check(580)
    payment.budget_day = None
    payment.state = "processing"
    check(580)
    payment.state = "captured"
    check(580)
    payment.state = "failed"
    check(229)
    db.rollback()
    check(580)
    db.delete(db.get(PaymentRecord, d.request_id))
    check(229)
    db.rollback()
    check(580)
