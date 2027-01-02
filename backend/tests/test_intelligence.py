"""Risk signals cannot expand authority; emergency dispatch limits serialize globally."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import MagicMock
import uuid

from fastapi.testclient import TestClient
import pytest
from app.api.main import app
from app.core.intelligence import assess, merchant_key
from app.core.intelligence_schemas import normalize_domain, IndicatorIn
from app.core.orchestrator import SentinelOrchestrator, ConflictError
from app.models.db import (
    Base,
    engine,
    SessionLocal,
    MerchantRiskProfile,
    ThreatIndicator,
    IntelligenceAssessment,
    DispatchGuard,
    DispatchClaim,
    RiskControlEvent,
    PaymentRecord,
    PolicyRecord,
)
from app.models.policy import AgentPolicy, TransactionRequest, VelocityLimit


def uid():
    return uuid.uuid4().hex


@pytest.fixture
def db():
    Base.metadata.create_all(engine)
    session = SessionLocal()
    for model in (
        DispatchGuard,
        DispatchClaim,
        MerchantRiskProfile,
        ThreatIndicator,
        RiskControlEvent,
    ):
        session.query(model).delete()
    session.commit()
    try:
        yield session
    finally:
        session.rollback()
        for model in (
            DispatchGuard,
            DispatchClaim,
            MerchantRiskProfile,
            ThreatIndicator,
            RiskControlEvent,
        ):
            session.query(model).delete()
        session.commit()
        session.close()


def make_policy(db, owner=None):
    aid = uid()
    p = AgentPolicy(
        "p_" + aid,
        "a_" + aid,
        owner or "owner_" + aid,
        velocity=VelocityLimit(100, 1440),
    )
    db.add(
        PolicyRecord(
            policy_id=p.policy_id,
            agent_id=p.agent_id,
            owner_human_id=p.owner_human_id,
            version=1,
            active=True,
            policy_json=p.to_dict(),
        )
    )
    db.commit()
    return p


def request(p, **changes):
    now = datetime.now(timezone.utc)
    data = dict(
        request_id="r_" + uid(),
        agent_id=p.agent_id,
        merchant_name="FreshMart",
        merchant_category="grocery",
        amount=29.29,
        requested_at_hour=now.hour,
        requested_at_iso=now.isoformat(),
        stated_intent=p.authorized_goal,
        raw_agent_goal=p.authorized_goal,
    )
    data.update(changes)
    return TransactionRequest(**data)


def profile(db, p, **changes):
    data = dict(
        owner_id=p.owner_human_id,
        merchant_name="FreshMart",
        merchant_key=merchant_key("FreshMart"),
        domain="shop.example",
        cyber_risk_score=10,
        source="operator",
        evidence="Reviewed evidence",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        updated_by="admin",
    )
    data.update(changes)
    row = MerchantRiskProfile(**data)
    db.add(row)
    db.commit()
    return row


def indicator(db, **changes):
    data = dict(
        indicator_id="i_" + uid(),
        domain="shop.example",
        source="operator",
        evidence="Confirmed by operator",
        confirmed=True,
        active=True,
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        updated_by="admin",
    )
    data.update(changes)
    row = ThreatIndicator(**data)
    db.add(row)
    db.commit()
    return row


def pending(db, p, amount=29.29):
    o = SentinelOrchestrator(db)
    o.gateway.create_order = MagicMock(
        return_value={"status": "mock", "order_id": "mock_" + uid()}
    )
    o.dispatch_payment = MagicMock()
    req = request(p, amount=amount)
    assert o.evaluate_transaction(p, req).verdict == "APPROVE"
    return req, o


@pytest.mark.parametrize(
    "value",
    [
        "https://shop.example/path",
        "shop.example.evil/path",
        "*.example.com",
        "127.0.0.1",
        "host",
        "a..example",
        "a:443.example",
        "-bad.example",
    ],
)
def test_invalid_domain(value):
    with pytest.raises(ValueError):
        normalize_domain(value)


def test_canonical_domain_and_merchant_identity():
    assert normalize_domain("SHOP.Example.") == "shop.example"
    assert normalize_domain("bücher.example") == "xn--bcher-kva.example"
    assert merchant_key("  ＦＲＥＳＨＭＡＲＴ  ") == "freshmart"


def test_unmapped_identity_is_unknown_and_cannot_bypass_policy(db):
    p = make_policy(db)
    result = assess(db, p, request(p))
    assert result["vendor"]["score"] is None
    assert result["coverage"] == "merchant_identity_unmapped"
    assert result["providers"]["mastercard_decision_intelligence"] == "not_connected"
    assert result["providers"]["recorded_future"] == "not_configured"
    assert (
        SentinelOrchestrator(db)
        .evaluate_transaction(p, request(p, amount=99999))
        .verdict
        == "BLOCK"
    )


@pytest.mark.parametrize("score,expired", [(80, False), (10, True)])
def test_vendor_high_risk_or_stale_evidence_holds(db, score, expired):
    p = make_policy(db)
    profile(
        db,
        p,
        cyber_risk_score=score,
        expires_at=datetime.now(timezone.utc) + timedelta(days=-1 if expired else 1),
    )
    req = request(p)
    decision = SentinelOrchestrator(db).evaluate_transaction(p, req)
    assert decision.verdict == "HOLD"
    assert db.get(PaymentRecord, req.request_id) is None
    assert db.get(IntelligenceAssessment, req.request_id).report["vendor"][
        "status"
    ] == ("stale" if expired else "current")


def test_confirmed_threat_blocks_canonical_merchant(db):
    p = make_policy(db)
    profile(db, p)
    indicator(db)
    req = request(p, merchant_name="  ＦｒｅｓｈＭａｒｔ ")
    assert SentinelOrchestrator(db).evaluate_transaction(p, req).verdict == "BLOCK"
    assert db.get(PaymentRecord, req.request_id) is None


@pytest.mark.parametrize("synthetic_mapping", [False, True])
def test_synthetic_evidence_never_claims_confirmed_block(db, synthetic_mapping):
    p = make_policy(db)
    profile(db, p, source="synthetic" if synthetic_mapping else "operator")
    indicator(db, source="operator" if synthetic_mapping else "synthetic")
    assert (
        SentinelOrchestrator(db).evaluate_transaction(p, request(p)).verdict == "HOLD"
    )


def test_domain_match_is_exact_and_owner_scoped(db):
    p = make_policy(db)
    profile(db, p, domain="shop.example.evil")
    indicator(db)
    assert assess(db, p, request(p))["recommendation"] == "PASS"
    other = make_policy(db)
    assert assess(db, other, request(other))["coverage"] == "merchant_identity_unmapped"


def test_expired_indicator_is_stale_not_confirmed(db):
    p = make_policy(db)
    profile(db, p)
    indicator(db, expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
    report = assess(db, p, request(p))
    assert report["recommendation"] == "HOLD"
    assert report["threat"]["status"] == "stale"
    assert report["threat"]["matches"] == []


def test_relation_signal_is_owner_scoped_and_not_fraud_probability(db):
    owner = uid()
    ps = [make_policy(db, owner) for _ in range(3)]
    for p in ps[:2]:
        for _ in range(2):
            SentinelOrchestrator(db).evaluate_transaction(p, request(p))
    profile(db, ps[2])
    report = assess(db, ps[2], request(ps[2]))
    assert report["recommendation"] == "HOLD"
    assert report["relations"]["agents_including_current"] == 3
    assert report["relations"]["calibrated"] is False
    other = make_policy(db)
    profile(db, other)
    assert assess(db, other, request(other))["relations"]["alert"] is False


def test_freeze_after_approval_preserves_reservation_and_resume_is_idempotent(db):
    p = make_policy(db)
    req, o = pending(db, p)
    guard = DispatchGuard(
        id=1, frozen=True, reason="Incident investigation", updated_by="admin"
    )
    db.add(guard)
    db.commit()
    assert (
        SentinelOrchestrator.dispatch_payment(o, req.request_id)["status"]
        == "guard_hold"
    )
    assert db.get(PaymentRecord, req.request_id).state == "pending"
    o.gateway.create_order.assert_not_called()
    guard.frozen = False
    db.commit()
    assert SentinelOrchestrator.dispatch_payment(o, req.request_id)["status"] == "mock"
    assert SentinelOrchestrator.dispatch_payment(o, req.request_id)["status"] == "mock"
    assert o.gateway.create_order.call_count == 1
    assert db.query(DispatchClaim).filter_by(request_id=req.request_id).count() == 1


def test_new_confirmed_threat_stops_already_approved_pending_payment(db):
    p = make_policy(db)
    req, o = pending(db, p)
    profile(db, p)
    indicator(db)
    assert (
        SentinelOrchestrator.dispatch_payment(o, req.request_id)["status"]
        == "guard_hold"
    )
    o.gateway.create_order.assert_not_called()
    assert (
        db.get(IntelligenceAssessment, req.request_id).report["coverage"]
        == "merchant_identity_unmapped"
    )


def test_review_cannot_override_new_confirmed_threat(db):
    p = make_policy(db)
    req = request(p, stated_intent="unclear purpose")
    o = SentinelOrchestrator(db)
    assert o.evaluate_transaction(p, req).verdict == "HOLD"
    profile(db, p)
    indicator(db)
    with pytest.raises(ConflictError):
        o.resolve_hold(req.request_id, "APPROVE")


def test_global_count_limit_serializes_different_agents(db):
    requests = [pending(db, make_policy(db))[0] for _ in range(2)]
    db.add(
        DispatchGuard(id=1, max_dispatches=1, reason="Count guard", updated_by="admin")
    )
    db.commit()

    def dispatch(req):
        local = SessionLocal()
        try:
            o = SentinelOrchestrator(local)
            o.gateway.create_order = MagicMock(
                return_value={"status": "mock", "order_id": "mock_" + uid()}
            )
            return o.dispatch_payment(req.request_id)["status"]
        finally:
            local.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(dispatch, requests))
    assert sorted(results) == ["guard_hold", "mock"]
    assert db.query(DispatchClaim).count() == 1


def test_amount_limit_uses_exact_paise_and_counts_failed_claims(db):
    p = make_policy(db)
    first, o = pending(db, p)
    second, o2 = pending(db, p)
    db.add(
        DispatchGuard(
            id=1, max_amount_paise=5857, reason="Exact money guard", updated_by="admin"
        )
    )
    db.commit()
    o.gateway.create_order.return_value = {"status": "failed"}
    assert (
        SentinelOrchestrator.dispatch_payment(o, first.request_id)["status"] == "failed"
    )
    assert (
        SentinelOrchestrator.dispatch_payment(o2, second.request_id)["status"]
        == "guard_hold"
    )
    o2.gateway.create_order.assert_not_called()
    claim = db.get(DispatchClaim, first.request_id)
    claim.claimed_at = datetime.now(timezone.utc) - timedelta(seconds=61)
    db.commit()
    assert (
        SentinelOrchestrator.dispatch_payment(o2, second.request_id)["status"] == "mock"
    )


def test_guard_api_is_admin_only_versioned_and_audited(db, monkeypatch):
    key = "o" * 40
    monkeypatch.setenv(
        "SENTINEL_CREDENTIALS",
        json.dumps(
            [{"key": key, "subject": "owner", "role": "owner", "owner_id": "someone"}]
        ),
    )
    c = TestClient(app)
    assert c.get("/risk/overview", headers={"X-API-Key": key}).status_code == 403
    assert (
        c.post(
            "/risk/guard",
            headers={"X-API-Key": key},
            json={"expected_version": 0, "frozen": True, "reason": "x"},
        ).status_code
        == 403
    )
    monkeypatch.setenv("SENTINEL_CREDENTIALS", "[]")
    headers = {"X-API-Key": "test-key-contracts"}
    body = {"expected_version": 0, "frozen": True, "reason": "Investigating"}
    assert c.post("/risk/guard", headers=headers, json=body).status_code == 200
    assert c.post("/risk/guard", headers=headers, json=body).status_code == 409
    assert db.query(RiskControlEvent).filter_by(kind="dispatch_guard").count() == 1
    assert c.get("/risk/overview", headers=headers).json()["guard"]["frozen"] is True


def test_evidence_api_scopes_snapshot_and_rejects_fake_provider_labels(db, monkeypatch):
    p = make_policy(db)
    c = TestClient(app)
    headers = {"X-API-Key": "test-key-contracts"}
    common = {
        "domain": "SHOP.Example.",
        "source": "operator",
        "evidence": "Reviewed",
        "expires_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
    }
    body = dict(
        common,
        owner_id=p.owner_human_id,
        merchant_name="FreshMart",
        cyber_risk_score=80,
    )
    assert c.post("/risk/merchants", headers=headers, json=body).status_code == 200
    req = request(p)
    assert SentinelOrchestrator(db).evaluate_transaction(p, req).verdict == "HOLD"
    assert (
        c.get("/risk/assessments/" + req.request_id, headers=headers).json()["vendor"][
            "score"
        ]
        == 80
    )
    assert (
        c.post(
            "/risk/indicators",
            headers=headers,
            json=dict(common, source="recorded_future", indicator_id="fake"),
        ).status_code
        == 422
    )
    key = "a" * 40
    monkeypatch.setenv(
        "SENTINEL_CREDENTIALS",
        json.dumps(
            [
                {
                    "key": key,
                    "subject": "unrelated",
                    "role": "agent",
                    "agent_ids": ["other"],
                }
            ]
        ),
    )
    assert (
        c.get(
            "/risk/assessments/" + req.request_id, headers={"X-API-Key": key}
        ).status_code
        == 403
    )


def test_evidence_requires_future_aware_expiry():
    with pytest.raises(ValueError):
        IndicatorIn(
            indicator_id="x",
            domain="shop.example",
            evidence="x",
            expires_at=datetime.now(),
        )


def test_dispatch_reads_transaction_once_and_skips_unlimited_window(db):
    from sqlalchemy import event

    req, worker = pending(db, make_policy(db))
    db.add(DispatchGuard(id=1, frozen=False, reason="No caps", updated_by="admin"))
    db.commit()
    statements = []

    def record(conn, cursor, statement, *args):
        statements.append(" ".join(statement.lower().split()))

    event.listen(db.bind, "before_cursor_execute", record)
    try:
        result = SentinelOrchestrator.dispatch_payment(worker, req.request_id)
    finally:
        event.remove(db.bind, "before_cursor_execute", record)
    assert result["status"] == "mock"
    assert not db.in_transaction()
    assert result["order_id"] == worker.gateway.create_order.return_value["order_id"]
    assert not any(" from decisions " in sql for sql in statements)
    assert sum(" from transactions " in sql for sql in statements) == 1
    assert not any(" from payments " in sql for sql in statements)
    assert any(" join payments " in sql for sql in statements)
    if engine.dialect.name == "postgresql":
        context = next(
            i for i, sql in enumerate(statements) if " join payments " in sql
        )
        assert "clock_timestamp()" in statements[context]
        assert any("pg_advisory_xact_lock(" in sql for sql in statements[:context])
        assert "select clock_timestamp()" not in statements
    if engine.dialect.name == "postgresql":
        assert (
            sum(
                "update payments " in sql and "update decisions " in sql
                for sql in statements
            )
            == 1
        )
    assert not any(" from dispatch_claims " in sql for sql in statements)
    assert db.get(DispatchClaim, req.request_id).amount_paise == 2929


def test_rule_block_skips_history_but_next_approval_reads_it(db):
    policy = make_policy(db)
    worker = SentinelOrchestrator(db)
    worker.gateway.create_order = MagicMock(
        return_value={"status": "mock", "order_id": "mock_" + uid()}
    )
    assert worker.evaluate_transaction(policy, request(policy)).verdict == "APPROVE"
    history = MagicMock(wraps=worker.audit._history_query)
    worker.audit._history_query = history
    assert (
        worker.evaluate_transaction(policy, request(policy, amount=99999)).verdict
        == "BLOCK"
    )
    history.assert_not_called()
    worker.gateway.create_order.return_value["order_id"] = "mock_" + uid()
    assert worker.evaluate_transaction(policy, request(policy)).verdict == "APPROVE"
    history.assert_called_once()
    assert history.call_args.args[0] == policy.agent_id


@pytest.mark.skipif(
    engine.dialect.name != "postgresql", reason="PostgreSQL advisory locks"
)
@pytest.mark.parametrize("cap", [None, "max_amount_paise", "max_dispatches"])
def test_dispatch_lock_scope(db, cap):
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError
    from app.core.intelligence import dispatch_transaction, GUARD_LOCK
    from app.core.locking import agent_transaction

    if cap:
        db.add(DispatchGuard(id=1, reason="cap", updated_by="admin", **{cap: 100}))
        db.commit()

    def expect_blocked(other, lock):
        other.execute(text("SET LOCAL lock_timeout = '200ms'"))
        with pytest.raises(OperationalError) as exc:
            with lock:
                pytest.fail("conflicting claim or control change entered")
        assert exc.value.orig.pgcode == "55P03"

    with SessionLocal() as other, dispatch_transaction(db, "first"):
        if cap:
            expect_blocked(other, dispatch_transaction(other, "second"))
        else:
            other.execute(text("SET LOCAL lock_timeout = '2s'"))
            with dispatch_transaction(other, "second"):
                pass
        expect_blocked(other, dispatch_transaction(other, "first"))
        expect_blocked(other, agent_transaction(other, GUARD_LOCK))
    with agent_transaction(db, GUARD_LOCK), SessionLocal() as other:
        expect_blocked(other, dispatch_transaction(other, "after"))


def test_compact_history_matches_audit_risk_score(db):
    from app.models.db import TransactionRecord
    from app.core.audit_logger import AuditLogger
    from app.core.risk_score import RiskScorer

    policy = make_policy(db)
    now = datetime.now(timezone.utc)
    states = ["created", "mock", "captured", "pending", "failed", "unknown"]
    payments = []
    for i in range(-1, 405):
        stamp = now - timedelta(minutes=i)
        req = request(
            policy,
            amount=10 + i / 100,
            requested_at_hour=stamp.hour,
            requested_at_iso=stamp.isoformat(),
            merchant_name=f"shop{i % 5}",
            merchant_category=f"category{i % 3}",
        )
        db.add(TransactionRecord(**vars(req)))
        payments.append(
            PaymentRecord(
                request_id=req.request_id,
                amount_paise=1000 + i,
                state="mock" if i < 0 else states[i % len(states)],
            )
        )
    db.flush()
    db.add_all(payments)
    # The fixture rolls these rows back so later finance scans start clean.
    db.flush()
    audit = AuditLogger(db)
    full = audit.approved_history(policy.agent_id, now, True)
    compact = audit.risk_history(policy.agent_id, now)
    assert len(compact) == len(full) == 200
    assert [tuple(item.request) for item in compact] == [
        (r.amount, r.requested_at_hour, r.merchant_name, r.merchant_category)
        for r in (item.request for item in full)
    ]
    probe = request(policy)
    scorer = RiskScorer()
    assert scorer.evaluate(compact, probe) == scorer.evaluate(full, probe)


@pytest.mark.skipif(
    engine.dialect.name != "postgresql", reason="Independent database sessions"
)
def test_duplicate_dispatch_creates_one_order(db):
    from threading import Barrier

    req, _ = pending(db, make_policy(db))
    start = Barrier(2)
    gateway = MagicMock(return_value={"status": "mock", "order_id": "mock_" + uid()})

    def dispatch():
        with SessionLocal() as local:
            worker = SentinelOrchestrator(local)
            worker.gateway.create_order = gateway
            start.wait(timeout=5)
            return worker.dispatch_payment(req.request_id)["status"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(dispatch) for _ in range(2)]
        states = [attempt.result() for attempt in attempts]
    assert "mock" in states
    assert set(states) <= {"mock", "processing"}
    gateway.assert_called_once()
    assert db.get(DispatchClaim, req.request_id).amount_paise == 2929


def test_authorization_context_refreshes_policy_and_keeps_global_replay(db):
    from app.core.orchestrator import _authorization_context

    policy = make_policy(db)
    purchase = request(policy)
    row, prior = _authorization_context(db, purchase)
    assert row.policy_id == policy.policy_id and prior is None
    worker = SentinelOrchestrator(db)
    worker.evaluate_transaction(policy, purchase, execute_payment=False)
    other = make_policy(db)
    collision = request(other, request_id=purchase.request_id)
    current, existing = _authorization_context(db, collision)
    assert current.policy_id == other.policy_id
    assert existing.agent_id == policy.agent_id

    # Simulate a policy update with a stale ORM object still in the identity map.
    db.query(PolicyRecord).filter_by(agent_id=other.agent_id).update(
        {"version": 2}, synchronize_session=False
    )
    assert current.version == 1
    assert _authorization_context(db, collision)[0].version == 2
    db.query(PolicyRecord).filter_by(agent_id=other.agent_id).update(
        {"active": False}, synchronize_session=False
    )
    assert tuple(_authorization_context(db, collision)) == (None, existing)
    assert tuple(_authorization_context(db, request(other))) == (None, None)


@pytest.mark.parametrize("mapped", [False, True])
def test_profile_assessment_uses_trusted_time_and_minimal_history(db, mapped):
    from sqlalchemy import event
    from app.models.db import TransactionRecord

    policy = make_policy(db)
    probe = request(policy, requested_at_iso="2000-01-01T00:00:00+00:00")
    if mapped:
        profile(db, policy)
        # The oldest row detects truncation but must not count as a match.
        rows = [
            vars(request(policy, merchant_name="Other" if i else "FreshMart"))
            for i in range(501)
        ]
        rows[-1]["merchant_name"] = "  ＦRESHmart "
        db.execute(TransactionRecord.__table__.insert(), rows)
        db.commit()

    statements = []

    def capture(conn, cursor, statement, *args):
        statements.append(" ".join(statement.lower().split()))

    event.listen(db.bind, "before_cursor_execute", capture)
    try:
        report = assess(db, policy, probe)
    finally:
        event.remove(db.bind, "before_cursor_execute", capture)

    stamp = datetime.fromisoformat(report["assessed_at"])
    assert stamp.tzinfo is not None and stamp.year > 2000
    assert report["relations"]["truncated"] is mapped
    assert report["relations"]["prior_matching_attempts"] == int(mapped)
    history = [sql for sql in statements if " from transactions " in sql]
    assert len(history) == int(mapped)
    if mapped:
        projection = history[0].split(" from transactions ")[0]
        assert "transactions.agent_id" in projection
        assert "transactions.merchant_name" in projection
        assert "transactions.raw_agent_goal" not in projection
        assert "transactions.stated_intent" not in projection
    if db.bind.dialect.name == "postgresql":
        clocks = [sql for sql in statements if "clock_timestamp()" in sql]
        assert len(clocks) == 1
        assert "merchant_risk_profiles" in clocks[0]


def test_profile_preserves_claim_and_commit_boundaries(db):
    from app.core.payment_timing import capture
    from app.models.db import TransactionRecord

    policy = make_policy(db)
    worker = SentinelOrchestrator(db)
    req = request(policy)

    def gateway(*args):
        assert not db.in_transaction()
        with SessionLocal() as observer:
            assert observer.get(PaymentRecord, req.request_id).state == "processing"
            assert observer.get(DispatchClaim, req.request_id).amount_paise == 2929
        return {"status": "mock", "order_id": "mock_" + uid()}

    worker.gateway.create_order = gateway
    with capture() as times:
        assert (
            worker.evaluate_transaction(policy, req, scenario_tag="probe").verdict
            == "APPROVE"
        )
    assert times["authorization"] >= times["authorization_commit"] > 0
    for part in ("evaluation_totals", "attempt_history", "risk_score"):
        assert 0 < times[part] <= times["authorization"]
    assert times["dispatch"] >= times["claim"] >= times["claim_commit"] > 0
    assert times["dispatch"] >= times["gateway"] + times["result_commit"]
    if engine.dialect.name == "postgresql":
        assert (
            times["agent_lock"] > 0
            and times["agent_held"] >= times["authorization_commit"]
            and times["agent_lock"] + times["agent_held"] <= times["authorization"]
            and times["guard_lock"] > 0
            and times["claim_lock"] > 0
        )
    assert db.get(PaymentRecord, req.request_id).state == "mock"
    tx = db.query(TransactionRecord).filter_by(request_id=req.request_id).one()
    assert tx.scenario_tag == "probe" and tx.created_at is not None
    assert tx.submitted_by == "internal" and tx.submitted_credential_version == 1
    assert (
        tx.stated_intent == req.stated_intent
        and tx.raw_agent_goal == req.raw_agent_goal
    )


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="PostgreSQL clock")
def test_authorization_reads_clock_with_locked_context(db):
    from sqlalchemy import event
    from app.core.orchestrator import _authorization_context
    from app.core.locking import agent_transaction

    policy = make_policy(db)
    purchase = request(policy, requested_at_iso="2000-01-01T00:00:00+00:00")
    statements = []

    def record(conn, cursor, sql, *args):
        statements.append(sql.lower())

    event.listen(db.bind, "before_cursor_execute", record)
    try:
        with agent_transaction(db, policy.agent_id):
            current, prior, stamp = _authorization_context(db, purchase, timed=True)
            assert current.agent_id == policy.agent_id and prior is None
            assert stamp.tzinfo and stamp.year > 2000
    finally:
        event.remove(db.bind, "before_cursor_execute", record)
    clocks = [i for i, sql in enumerate(statements) if "clock_timestamp()" in sql]
    assert len(clocks) == 1
    assert (
        "transactions" in statements[clocks[0]] and "policies" in statements[clocks[0]]
    )
    assert any("pg_advisory_xact_lock" in sql for sql in statements[: clocks[0]])


def test_dispatch_expiry_during_guard_never_calls_gateway(db, monkeypatch):
    from app.core import orchestrator
    from app.models.db import DecisionRecord

    req, worker = pending(db, make_policy(db))

    def expire(session, tx):
        payment = session.get(PaymentRecord, req.request_id)
        payment.dispatch_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        session.flush()

    monkeypatch.setattr(orchestrator, "confirmed_dispatch_threat", expire)
    assert SentinelOrchestrator.dispatch_payment(worker, req.request_id) == {
        "status": "expired"
    }
    worker.gateway.create_order.assert_not_called()
    assert db.get(DispatchClaim, req.request_id) is None
    assert db.get(PaymentRecord, req.request_id).state == "expired"
    assert (
        db.query(DecisionRecord)
        .filter_by(request_id=req.request_id)
        .one()
        .razorpay_status
        == "expired"
    )


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="PostgreSQL append CTE")
@pytest.mark.parametrize("with_history", [False, True])
def test_append_attempt_is_atomic_with_history_and_rollback(db, with_history):
    from sqlalchemy import event
    from app.core.audit_logger import AuditLogger
    from app.models.db import TransactionRecord

    policy = make_policy(db)
    worker = SentinelOrchestrator(db)
    if with_history:
        worker.gateway.create_order = MagicMock(
            return_value={"status": "mock", "order_id": "mock_" + uid()}
        )
        assert worker.evaluate_transaction(policy, request(policy)).verdict == "APPROVE"
    req = request(policy)
    audit = AuditLogger(db)
    expected = audit.risk_history(
        policy.agent_id, datetime.fromisoformat(req.requested_at_iso)
    )
    assert bool(expected) == with_history
    sql = []

    def capture(conn, cursor, statement, *args):
        sql.append(statement.lower())

    event.listen(db.bind, "before_cursor_execute", capture)
    try:
        actual = audit.append_attempt(
            req, "history-probe", "tester", 7, read_history=True
        )
    finally:
        event.remove(db.bind, "before_cursor_execute", capture)
    assert actual == expected
    assert len(sql) == 1
    assert "insert into transactions" in sql[0] and "risk_observations" in sql[0]
    query = db.query(TransactionRecord).filter_by(request_id=req.request_id)
    row = query.one()
    assert (row.scenario_tag, row.submitted_by, row.submitted_credential_version) == (
        "history-probe",
        "tester",
        7,
    )
    for key, value in vars(req).items():
        assert (float(row.amount) if key == "amount" else getattr(row, key)) == value
    db.rollback()
    assert query.one_or_none() is None
