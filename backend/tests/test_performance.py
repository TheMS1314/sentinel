"""PostgreSQL shared-budget workload. No network or payment dispatch."""

import gc
import json
import os
import pytest
from sqlalchemy.exc import OperationalError, TimeoutError
from app.core.budgets import totals, month_now
from app.core.orchestrator import SentinelOrchestrator
from app.core.startup_heap import startup_heap
from app.loadtest.paced import measure, percentiles, summarize
from app.models.db import (
    SessionLocal,
    engine,
    PolicyRecord,
    PaymentRecord,
    LedgerTransfer,
    TransactionRecord,
    DecisionRecord,
)
from test_budgets import estate as estate, plan, evaluator
from test_intelligence import request


def test_tail_and_incomplete_runs():
    assert percentiles(range(1, 101)) == dict(p50_ms=50, p95_ms=95, p99_ms=99)
    assert percentiles([])["p95_ms"] is None
    result = summarize([("APPROVE", 180, 10), ("unavailable", 4, 2)], 3, 1, 2)
    assert result["start_lag"]["p95_ms"] == 170
    assert result["dropped"] == result["failed"] == 1
    assert result["decisions_per_second"] == 0.5
    # Both successful and failed attempts occupy workers. Dropped arrivals do not.
    assert result["mean_busy_workers"] == 0.006
    assert summarize([], 3, 1, 1)["mean_busy_workers"] == 0
    assert not result["meets_target"]
    assert not summarize([("BLOCK", 250, 20)], 1, 1, 1)["meets_target"]
    assert summarize([("HOLD", 249, 10)], 1, 1, 1)["meets_target"]


@pytest.mark.parametrize(
    "rate,seconds,workers",
    [(0, 1, 1), (101, 1, 1), (20, 1801, 1), (100, 500, 1), (1, 1, 33), (True, 1, 1)],
)
def test_limits(rate, seconds, workers):
    with pytest.raises(ValueError):
        measure(None, rate=rate, seconds=seconds, workers=workers)


@pytest.fixture
def worker_heap(estate):
    with startup_heap() as enabled:
        yield enabled


@pytest.mark.skipif(
    engine.dialect.name != "postgresql", reason="Requires disposable PostgreSQL"
)
def test_paced_shared_budget(worker_heap, estate):
    db, org, teams, policies = estate
    profile = os.getenv("SENTINEL_PERFORMANCE_PROFILE", "smoke")
    steady, burst = {
        "smoke": (2, 1),
        "short": (30, 5),
        "endurance": (600, 5),
        "pilot": (1800, 60),
    }[profile]
    # One paise each. The organization reaches its limit halfway through a
    # fully delivered burst. Do not let unrelated velocity limits mask contention.
    cap = steady * 20 + burst * 50
    for policy in policies:
        policy.velocity.max_count = 100000
        db.query(PolicyRecord).filter_by(
            agent_id=policy.agent_id
        ).one().policy_json = policy.to_dict()
    db.commit()
    config = plan(estate, organization=cap)

    class LocalWorker(SentinelOrchestrator):
        def dispatch_payment(self, request_id):
            pass

    def submit(i):
        policy = policies[i % len(policies)]
        with SessionLocal() as session:
            try:
                return (
                    LocalWorker(session)
                    .evaluate_transaction(policy, request(policy, amount=0.01))
                    .verdict
                )
            except OperationalError as exc:
                return (
                    "lock_timeout"
                    if getattr(exc.orig, "pgcode", None) == "55P03"
                    else "unavailable"
                )
            except TimeoutError:
                return "pool_timeout"

    # Collect setup garbage once. Automatic collection stays enabled throughout.
    gc.collect()
    reports = {}
    for label, rate, seconds in [("steady", 20, steady), ("burst", 100, burst)]:
        reports[label] = measure(
            submit,
            rate=rate,
            seconds=seconds,
            workers=2 if profile == "smoke" else 8,
            isolated=True,
            warm_connection=engine.connect
            if os.getenv("SENTINEL_LOAD_WARM_POOL") == "1"
            else None,
            stop_on_drop=profile == "pilot"
            and os.getenv("SENTINEL_STOP_ON_DROP") == "1",
        )
        reports[label]["startup_objects_frozen"] = worker_heap
        reports[label]["clock_cpu"] = os.getenv("SENTINEL_LOAD_CLOCK_CPU")
        reports[label]["backup_cpu"] = os.getenv("SENTINEL_LOAD_BACKUP_CPU")
        print("SENTINEL_LOAD", label, json.dumps(reports[label]), flush=True)
    ids = db.query(TransactionRecord.request_id).filter(
        TransactionRecord.agent_id.in_([p.agent_id for p in policies])
    )
    approved = {
        r[0]
        for r in db.query(DecisionRecord.request_id).filter(
            DecisionRecord.request_id.in_(ids), DecisionRecord.verdict == "APPROVE"
        )
    }
    payments = db.query(PaymentRecord).filter(PaymentRecord.request_id.in_(ids)).all()
    entries = db.query(LedgerTransfer).filter(LedgerTransfer.request_id.in_(ids)).all()
    assert approved and approved == {p.request_id for p in payments} == {
        r.request_id for r in entries
    }
    assert len(entries) == len(approved)
    assert all(p.amount_paise == 1 and p.state == "pending" for p in payments)
    assert all(
        r.amount_paise == 1 and r.debit == "reserved" and r.credit == "available"
        for r in entries
    )
    month = month_now(db)
    raw = totals(db, org, month, config["teams"])
    assert raw == totals(db, org, month, config["teams"], projected=True)
    assert raw["organization"] == len(approved) <= cap
    assert ids.count() == sum(r["decisions"] for r in reports.values())
    completed = sum(r["decisions"] for r in reports.values())
    assert all(r["failed"] == 0 and r["decisions"] > 0 for r in reports.values()), (
        reports
    )
    assert len(approved) == min(cap, completed)
    assert sum(r["outcomes"].get("BLOCK", 0) for r in reports.values()) == max(
        0, completed - cap
    )
    if profile == "pilot":
        assert all(r["meets_target"] for r in reports.values())


def test_bounded_driver_counts_failures_and_redacts_errors():
    def submit(i):
        if i == 0:
            raise RuntimeError("private text")
        return "not-a-verdict"

    result = measure(submit, rate=2, seconds=1, workers=1)
    assert result["outcomes"] == {"error": 1, "invalid": 1}
    assert result["scheduled_latency"]["p95_ms"] is None
    assert not result["complete"] and not result["meets_target"]
    assert "private text" not in json.dumps(result)


def test_context_bounds_queries_and_counts_blocks(estate):
    from sqlalchemy import event
    from app.core.audit_logger import AuditLogger
    from test_intelligence import request

    db, _, _, policies = estate
    plan(estate)
    p = policies[0]
    worker = evaluator(db)
    assert worker.evaluate_transaction(p, request(p, amount=5000)).verdict == "BLOCK"
    approved = request(p, amount=2.29)
    assert worker.evaluate_transaction(p, approved).verdict == "APPROVE"
    db.get(PaymentRecord, approved.request_id).state = "mock"
    db.commit()
    db.expunge_all()
    conn = db.connection()
    statements = []

    def count(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(conn, "before_cursor_execute", count)
    try:
        history, spent, attempts = AuditLogger(db).evaluation_context(request(p), p)
    finally:
        event.remove(conn, "before_cursor_execute", count)
    assert len(statements) == 2
    assert attempts == 2 and spent == 229
    assert len(history) == 1 and history[0].verdict == "APPROVE"
    assert "policy_snapshot" not in statements[-1]
    assert history[0].request == approved
    assert history[0].payment_status == "mock"
    assert "submitted_credential_version" not in statements[-1]


def test_database_counts_skip_history_scans(estate):
    from app.core.rule_engine import RuleEngine

    class UnreadableHistory(list):
        def __iter__(self):
            pytest.fail("Database totals already cover spend and velocity")

    policy = estate[-1][0]
    txn = request(policy)
    rules = RuleEngine()
    expected = rules.evaluate(policy, txn, [])
    assert "velocity_limit" in expected.checked_rules
    assert (
        rules.evaluate(
            policy, txn, UnreadableHistory(), reserved_total_paise=0, attempt_count=0
        )
        == expected
    )


@pytest.mark.parametrize("late", [True, False])
def test_drop_diagnostics(monkeypatch, late):
    from app.loadtest import paced

    ticks = iter([0, 0, 1 if late else 0, 1, 1])
    monkeypatch.setattr(paced, "perf_counter", lambda: next(ticks))

    class Busy:
        def acquire(self, blocking):
            assert not late and not blocking
            return False

    monkeypatch.setattr(paced, "BoundedSemaphore", lambda _: Busy())
    report = measure(None, rate=1, seconds=1)
    assert report["dropped"] == 1
    assert report["dropped_late"] == int(late)
    assert report["dropped_saturated"] == int(not late)
    assert report["first_drop"]["index"] == 0
    assert not report["meets_target"]


def test_stop_on_drop_fails_without_submitting(monkeypatch):
    from app.loadtest import paced

    ticks = iter([0, 0, 1])
    monkeypatch.setattr(paced, "perf_counter", lambda: next(ticks))
    with pytest.raises(AssertionError, match="Missed arrival 0 .*late"):
        measure(None, rate=1, seconds=1, stop_on_drop=True)


def test_completed_tasks_are_counted_once(monkeypatch):
    from app.loadtest import paced

    class Immediate:
        def __init__(self, max_workers):
            self.outstanding = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            assert self.outstanding == 0

        def submit(self, invoke, i, due):
            from concurrent.futures import Future

            result = Future()
            result.set_result(invoke(i, due))
            self.outstanding += 1
            assert self.outstanding <= 2

            def take():
                self.outstanding -= 1
                return Future.result(result)

            result.result = take
            return result

    monkeypatch.setattr(paced, "ThreadPoolExecutor", Immediate)
    monkeypatch.setattr(paced, "sleep", lambda _: None)
    monkeypatch.setattr(paced, "perf_counter", lambda: 0)
    result = measure(
        lambda i: "BLOCK" if i % 2 else "APPROVE", rate=7, seconds=1, workers=1
    )
    assert result["outcomes"] == {"APPROVE": 4, "BLOCK": 3}
    assert result["dropped"] == 0


def test_deterministic_approval_skips_semantic_initialization(estate, monkeypatch):
    from app.core import orchestrator

    db, _, _, policies = estate
    plan(estate)

    def unexpected(*args, **kwargs):
        pytest.fail("Deterministic approval should skip retrieval and inference setup")

    monkeypatch.setattr(orchestrator, "CaseRetriever", unexpected)
    monkeypatch.setattr(orchestrator, "LLMReasoner", unexpected)
    assert (
        evaluator(db).evaluate_transaction(policies[0], request(policies[0])).verdict
        == "APPROVE"
    )


def test_isolated_clock_bounds_queued_work_during_parent_pause(monkeypatch):
    import time
    from app.loadtest import paced

    # Stall the receiver before it can dispatch the first task. A slot must
    # already be occupied, even though the worker hasn't seen the request.
    class StalledPool(paced.ThreadPoolExecutor):
        def submit(self, *args, **kwargs):
            time.sleep(1.1)
            return super().submit(*args, **kwargs)

    monkeypatch.setattr(paced, "ThreadPoolExecutor", StalledPool)
    calls = []

    def submit(index):
        calls.append(index)
        return "APPROVE"

    result = measure(submit, rate=4, seconds=1, workers=1, isolated=True)
    assert result["isolated_clock"] and calls == [0]
    assert (
        result["dropped"] == result["dropped_late"] + result["dropped_saturated"] == 3
    )
    assert result["start_lag"]["p95_ms"] >= 1000
    assert not result["meets_target"]


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="PostgreSQL exposure")
def test_pending_context_avoids_history_scan(estate):
    from sqlalchemy import event
    from app.core.audit_logger import AuditLogger

    db, _, _, policies = estate
    plan(estate)
    policy = policies[0]
    worker = evaluator(db)
    for amount in (2.29, 3.50):
        assert (
            worker.evaluate_transaction(policy, request(policy, amount=amount)).verdict
            == "APPROVE"
        )

    statements = []
    conn = db.connection()

    def collect(conn, cursor, statement, *args):
        statements.append(statement.lower())

    event.listen(conn, "before_cursor_execute", collect)
    try:
        assert AuditLogger(db).evaluation_context(request(policy), policy) == (
            [],
            579,
            2,
        )
    finally:
        event.remove(conn, "before_cursor_execute", collect)
    assert len(statements) == 1
    assert "payment_exposure" in statements[0] and "payments" not in statements[0]


@pytest.mark.parametrize("minutes", [1, 2, 17, 1440])
def test_velocity_exact_boundaries_and_rollback(estate, minutes):
    from datetime import datetime, timedelta, timezone
    from app.core.audit_logger import AuditLogger

    db, _, _, policies = estate
    policy = policies[0]
    policy.velocity.window_minutes = minutes
    audit = AuditLogger(db)
    end = datetime(2026, 1, 1, 0, 0, 30, 123456, tzinfo=timezone.utc)
    start = end - timedelta(minutes=minutes)
    tick = timedelta(microseconds=1)
    events = [
        start - tick,
        start,
        start + tick,
        start + timedelta(seconds=40),
        end - tick,
        end,
        end + tick,
    ]

    def at(policy, stamp):
        return request(
            policy, requested_at_iso=stamp.isoformat(), requested_at_hour=stamp.hour
        )

    for stamp in reversed(events):
        audit.log_transaction(at(policy, stamp))
    audit.log_transaction(at(policies[1], end))
    probe = at(policy, end)
    assert audit.evaluation_context(probe, policy) == ([], 0, 5)
    db.query(TransactionRecord).filter_by(agent_id=policy.agent_id).delete()
    assert audit.evaluation_context(probe, policy) == ([], 0, 0)
    db.rollback()
    assert audit.evaluation_context(probe, policy) == ([], 0, 0)


def test_heap_tuning_restores_process_state(monkeypatch):
    actions = []
    monkeypatch.setattr(gc, "get_freeze_count", lambda: 0)
    for name in ("collect", "freeze", "unfreeze"):
        monkeypatch.setattr(gc, name, lambda action=name: actions.append(action))
    monkeypatch.delenv("SENTINEL_FREEZE_STARTUP_HEAP", raising=False)
    with startup_heap():
        assert not actions
    monkeypatch.setenv("SENTINEL_FREEZE_STARTUP_HEAP", "1")
    with pytest.raises(RuntimeError):
        with startup_heap():
            assert actions == ["collect", "freeze"]
            raise RuntimeError("worker failed")
    assert actions == ["collect", "freeze", "unfreeze"]
    monkeypatch.setattr(gc, "get_freeze_count", lambda: 5)
    with startup_heap() as enabled:
        assert enabled
    assert actions[3:] == ["collect", "freeze"]


def test_optional_clock_affinity(monkeypatch):
    from app.loadtest import paced
    from unittest.mock import MagicMock

    affinity = MagicMock()
    monkeypatch.setattr(os, "sched_setaffinity", affinity, raising=False)
    monkeypatch.delenv("SENTINEL_LOAD_BACKUP_CPU", raising=False)
    monkeypatch.setenv("SENTINEL_LOAD_CLOCK_CPU", "4")
    monkeypatch.setattr(paced, "_clock", lambda **kwargs: iter(()))
    paced._send_clock(MagicMock())
    affinity.assert_called_once_with(0, {4})


def test_one_claim_per_deadline(monkeypatch):
    from app.loadtest import paced
    from threading import BoundedSemaphore

    monkeypatch.setattr(paced, "perf_counter", lambda: 0)
    slots = BoundedSemaphore(1)
    schedule = paced._Schedule(4, 1, slots, False)
    assert schedule.claim(0, 0, secondary=True) == (0, 0)
    assert schedule.claim(0, 0) is None
    monkeypatch.setattr(paced, "perf_counter", lambda: 0.25)
    assert schedule.claim(1, 0.25) is None
    slots.release()
    assert schedule.claim(1, 0.25) is None
    monkeypatch.setattr(paced, "perf_counter", lambda: 0.75)
    assert schedule.claim(2, 0.5) is None
    assert schedule.claim(3, 0.75) == (3, 0.75)
    assert schedule.result()[1][1:3] == (1, 1)
    assert schedule.backup_claims == 1
    assert schedule.max_lag == 0.25


def test_paired_clock_and_pool_warmup(monkeypatch):
    from contextlib import contextmanager
    from threading import get_ident

    cores = sorted(getattr(os, "sched_getaffinity", lambda _: set())(0))
    if len(cores) < 2:
        pytest.skip("Two Linux CPUs required")
    monkeypatch.setenv("SENTINEL_LOAD_CLOCK_CPU", str(cores[0]))
    monkeypatch.setenv("SENTINEL_LOAD_BACKUP_CPU", str(cores[1]))
    active = set()
    warmed = set()
    calls = []

    @contextmanager
    def connect():
        active.add(get_ident())
        warmed.add(get_ident())
        yield
        active.remove(get_ident())

    def submit(i):
        assert not active and get_ident() in warmed
        calls.append(i)
        return "APPROVE"

    result = measure(
        submit, rate=4, seconds=1, workers=2, isolated=True, warm_connection=connect
    )
    assert len(warmed) == 2 and result["warmed_pool"]
    assert sorted(calls) == list(range(4))
    assert result["complete"]
