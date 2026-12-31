"""Shared revocation, scope/version fencing and one-time bootstrap across sessions."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from app.api.main import app, _process_single_evaluation
from app.api.authority import CredentialChange
from app.core.auth import authenticate, principal_for_subject
from app.core.credential_admin import bootstrap, change
from app.core.orchestrator import SentinelOrchestrator, ConflictError
from app.models.db import (
    Base,
    engine,
    SessionLocal,
    ServiceCredential,
    RiskControlEvent,
)
from test_intelligence import make_policy, request

KEY = "initial-admin-key-" + "x" * 32


@pytest.fixture
def db(monkeypatch):
    Base.metadata.create_all(engine)
    monkeypatch.setenv("SENTINEL_AUTH_BACKEND", "database")
    monkeypatch.setenv(
        "SENTINEL_CREDENTIALS",
        json.dumps([{"key": KEY, "subject": "shared-admin", "role": "admin"}]),
    )
    with SessionLocal() as session:
        session.query(ServiceCredential).delete()
        session.commit()
        bootstrap(session)
        yield session
        session.rollback()
        session.query(ServiceCredential).delete()
        session.commit()


def admin():
    return authenticate(KEY)


def test_credential_expiry_uses_authority_clock_even_when_replica_clock_lags(db):
    from app.core.auth import assert_current_principal

    principal = admin()
    expires = datetime.now(timezone.utc) + timedelta(days=1)
    db.get(ServiceCredential, "shared-admin").expires_at = expires
    db.commit()
    with patch(
        "app.core.auth.processing_time", return_value=expires + timedelta(seconds=1)
    ):
        with pytest.raises(HTTPException):
            authenticate(KEY)
        with pytest.raises(HTTPException):
            assert_current_principal(principal, db)


def test_browser_session_issue_and_expiry_share_database_clock(db):
    from app.models.db import BrowserSession
    from app.core.auth import digest

    trusted = datetime.now(timezone.utc) - timedelta(days=2)
    client = TestClient(app)
    with patch("app.api.main.processing_time", return_value=trusted):
        response = client.post(
            "/auth/login",
            json={"credential": KEY},
            headers={"Origin": "http://localhost:5173"},
        )
    assert response.status_code == 200
    row = db.get(BrowserSession, digest(client.cookies.get("sentinel_session")))
    assert row.expires_at.replace(tzinfo=timezone.utc) == trusted + timedelta(hours=8)
    with patch(
        "app.core.auth.processing_time", return_value=trusted + timedelta(hours=7)
    ):
        assert client.get("/auth/me").status_code == 200
    with patch(
        "app.core.auth.processing_time", return_value=trusted + timedelta(hours=9)
    ):
        assert client.get("/auth/me").status_code == 401


def action(db, subject, kind, version, **fields):
    return change(
        db,
        admin(),
        CredentialChange(
            subject=subject, action=kind, expected_version=version, **fields
        ),
    )


def test_bootstrap_hashes_keys_and_never_resurrects_revoked_authority(db, monkeypatch):
    row = db.get(ServiceCredential, "shared-admin")
    assert row.key_hash != KEY and len(row.key_hash) == 64
    other = action(db, "second-admin", "create", 0, role="admin")
    action(db, "second-admin", "revoke", 1)
    monkeypatch.setenv(
        "SENTINEL_CREDENTIALS",
        json.dumps(
            [{"key": other["credential"], "subject": "second-admin", "role": "admin"}]
        ),
    )
    assert bootstrap(db) is False
    with pytest.raises(HTTPException):
        authenticate(other["credential"])


def test_rotation_is_immediate_across_independent_sessions_and_revokes_cookie(db):
    created = action(db, "human", "create", 0, role="owner", owner_id="o")
    client = TestClient(app)
    response = client.post(
        "/auth/login",
        json={"credential": created["credential"]},
        headers={"Origin": "http://localhost:5173"},
    )
    assert response.status_code == 200
    assert client.get("/auth/me").status_code == 200
    rotated = action(db, "human", "rotate", 1)
    with SessionLocal() as other:
        assert other.get(ServiceCredential, "human").version == 2
    with pytest.raises(HTTPException):
        authenticate(created["credential"])
    assert authenticate(rotated["credential"]).credential_version == 2
    assert client.get("/auth/me").status_code == 401


def test_plaintext_keys_are_not_in_list_or_audit_and_stale_mutation_conflicts(db):
    issued = action(db, "robot", "create", 0, role="agent", agent_ids=["a"])
    c = TestClient(app)
    headers = {"X-API-Key": KEY}
    listed = c.get("/credentials", headers=headers)
    assert (
        listed.status_code == 200
        and issued["credential"] not in listed.text
        and "key_hash" not in listed.text
    )
    audit = [r.after for r in db.query(RiskControlEvent).filter_by(entity_id="robot")]
    assert issued["credential"] not in json.dumps(audit)
    with pytest.raises(HTTPException) as error:
        action(db, "robot", "rotate", 0)
    assert error.value.status_code == 409


def test_last_administrator_cannot_be_revoked_or_demoted(db):
    for kind, extra in [("revoke", {}), ("scope", {"role": "owner", "owner_id": "o"})]:
        with pytest.raises(HTTPException) as error:
            action(db, "shared-admin", kind, 1, **extra)
        assert error.value.status_code == 409


def test_temporary_admin_cannot_replace_the_only_permanent_admin(db):
    expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    action(db, "temporary", "create", 0, role="admin", expires_at=expiry)
    for kind, fields in (
        ("revoke", {}),
        ("scope", {"role": "owner", "owner_id": "o"}),
        ("rotate", {"expires_at": expiry}),
    ):
        with pytest.raises(HTTPException) as error:
            action(db, "shared-admin", kind, 1, **fields)
        assert error.value.status_code == 409
    action(db, "temporary", "rotate", 1)
    assert action(db, "shared-admin", "revoke", 1)["principal"]["active"] is False


def test_rotation_fences_old_queued_commands_and_pending_dispatch(db):
    p = make_policy(db)
    robot = action(db, "robot", "create", 0, role="agent", agent_ids=[p.agent_id])
    req = request(p)
    o = SentinelOrchestrator(db)
    o.dispatch_payment = MagicMock()
    o.evaluate_transaction(p, req, actor_id="robot", actor_version=1)
    action(db, "robot", "rotate", 1)
    assert (
        SentinelOrchestrator.dispatch_payment(o, req.request_id)["status"]
        == "guard_hold"
    )
    with pytest.raises(ValueError):
        _process_single_evaluation(
            dict(request(p).__dict__, _submitted_by="robot", _submitted_version=1)
        )
    with pytest.raises(ConflictError):
        o.evaluate_transaction(p, request(p), actor_id="robot", actor_version=1)
    with pytest.raises(HTTPException):
        authenticate(robot["credential"])


def test_expired_credentials_are_not_authenticated(db):
    result = action(db, "temporary", "create", 0, role="owner", owner_id="o")
    row = db.get(ServiceCredential, "temporary")
    row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    with pytest.raises(HTTPException):
        authenticate(result["credential"])
    assert principal_for_subject("temporary") is None


def test_non_admin_cannot_manage_credentials(db):
    result = action(db, "owner", "create", 0, role="owner", owner_id="o")
    client = TestClient(app)
    assert (
        client.get(
            "/credentials", headers={"X-API-Key": result["credential"]}
        ).status_code
        == 403
    )


def test_admin_issue_response_is_not_cached(db):
    c = TestClient(app)
    response = c.post(
        "/credentials",
        headers={"X-API-Key": KEY},
        json={
            "subject": "agent2",
            "action": "create",
            "expected_version": 0,
            "role": "agent",
            "agent_ids": ["a"],
        },
    )
    assert (
        response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    )


def test_existing_authority_does_not_require_old_bootstrap_material(db, monkeypatch):
    monkeypatch.delenv("SENTINEL_CREDENTIALS")
    assert bootstrap(db) is False


def test_reconciliation_rechecks_admin_version_after_provider_io(db):
    from app.models.db import PaymentRecord
    from app.core.auth import digest

    p = make_policy(db)
    req = request(p)
    o = SentinelOrchestrator(db)
    o.dispatch_payment = MagicMock()
    assert o.evaluate_transaction(p, req, actor_id="shared-admin").verdict == "APPROVE"

    def provider(*args, **kwargs):
        with SessionLocal() as other:
            credential = other.get(ServiceCredential, "shared-admin")
            credential.key_hash = digest("replacement-key-not-disclosed")
            credential.version += 1
            other.commit()
        return dict(order_id="order_contract", status="created")

    from unittest.mock import patch

    with patch(
        "app.core.razorpay_gateway.RazorpayGateway.reconcile", side_effect=provider
    ):
        result = TestClient(app).post(
            "/payments/" + req.request_id + "/reconcile",
            json={"order_id": "order_contract"},
            headers={"X-API-Key": KEY},
        )
    assert result.status_code == 401
    db.expire_all()
    assert db.get(PaymentRecord, req.request_id).state == "pending"


@pytest.mark.parametrize(
    "subject", ["internal", "legacy", "system", "privileged-operator"]
)
def test_reserved_service_identity_cannot_be_issued(db, subject, monkeypatch):
    from app.core.auth import credentials, principal_from_row

    with pytest.raises(HTTPException) as error:
        action(db, subject, "create", 0, role="admin")
    assert error.value.status_code == 422
    monkeypatch.setenv(
        "SENTINEL_CREDENTIALS",
        json.dumps([dict(subject=subject, key=KEY, role="admin")]),
    )
    with pytest.raises(RuntimeError):
        credentials()
    assert (
        principal_from_row(
            ServiceCredential(subject=subject, active=True, role="admin"),
            now=datetime.now(timezone.utc),
        )
        is None
    )


def test_scope_change_cannot_upgrade_old_key_or_browser_session(db):
    expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    old = action(
        db, "operator", "create", 0, role="owner", owner_id="o", expires_at=expiry
    )
    client = TestClient(app)
    assert (
        client.post(
            "/auth/login",
            json={"credential": old["credential"]},
            headers={"Origin": "http://localhost:5173"},
        ).status_code
        == 200
    )
    new = action(db, "operator", "scope", 1, role="admin")
    assert client.get("/auth/me").status_code == 401
    with pytest.raises(HTTPException):
        authenticate(old["credential"])
    assert authenticate(new["credential"]).role == "admin"
    assert new["principal"]["expires_at"] == old["principal"]["expires_at"]
    action(db, "operator", "revoke", 2)
    with pytest.raises(HTTPException):
        action(db, "operator", "scope", 3, role="admin")


def test_scenarios_cannot_dispatch_or_be_replayed_as_purchases(db):
    from app.models.db import PaymentRecord, TransactionRecord

    p = make_policy(db)
    order = request(p)
    client = TestClient(app)
    with (
        patch("app.api.main.PurchasingAgent.run", return_value=[order]),
        patch.object(SentinelOrchestrator, "dispatch_payment") as dispatch,
    ):
        result = client.post(
            "/simulate",
            json=dict(agent_id=p.agent_id, mode="well_behaved"),
            headers={"X-API-Key": KEY},
        )
        assert result.status_code == 200, result.text
        assert result.json()["results"][0]["decision"]["verdict"] == "APPROVE"
        queued = request(p)
        result = _process_single_evaluation(
            dict(
                queued.__dict__,
                _submitted_by="shared-admin",
                _submitted_version=1,
                scenario_tag="well_behaved",
            )
        )
        assert result["verdict"] == "APPROVE"
        for item in (order, queued):
            assert db.get(PaymentRecord, item.request_id) is None
            assert (
                db.query(TransactionRecord)
                .filter_by(request_id=item.request_id)
                .one()
                .submitted_by
                == "shared-admin"
            )
            with pytest.raises(ConflictError, match="execution context"):
                SentinelOrchestrator(db).evaluate_transaction(
                    p, item, actor_id="shared-admin"
                )
        dispatch.assert_not_called()


def test_production_queue_requires_authenticated_submitter(monkeypatch):
    monkeypatch.setenv("SENTINEL_ENV", "production")
    with pytest.raises(ValueError, match="submitting authority"):
        _process_single_evaluation({"agent_id": "test"})


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="PostgreSQL row locks")
def test_authority_reads_overlap_but_revocation_waits_for_commit(db):
    from sqlalchemy import text, update
    from sqlalchemy.exc import OperationalError
    from app.core.auth import locked_authority

    subject = "robot"
    action(db, subject, "create", 0, role="agent", agent_ids=["a"])
    first = locked_authority(db, subject)
    assert first is not None
    with SessionLocal() as other:
        other.execute(text("SET LOCAL lock_timeout = '1s'"))
        assert locked_authority(other, subject) == first
        other.commit()
        revoke = (
            update(ServiceCredential)
            .where(ServiceCredential.subject == subject)
            .values(active=False)
        )
        other.execute(text("SET LOCAL lock_timeout = '200ms'"))
        with pytest.raises(OperationalError) as exc:
            other.execute(revoke)
        assert exc.value.orig.pgcode == "55P03"
        other.rollback()
        db.commit()
        other.execute(revoke)
        other.commit()
    assert locked_authority(db, subject) is None


@pytest.mark.parametrize("managed", [False, True])
def test_loaded_policy_preserves_credential_scope(db, managed):
    from app.core.auth import Principal
    from app.models.db import PolicyRecord

    owner = "orgteam:example" if managed else "example"
    p = make_policy(db, owner=owner)
    row = db.query(PolicyRecord).filter_by(policy_id=p.policy_id).one()
    for role in ("admin", "agent", "owner", "reviewer"):
        for binding in ("", owner, "another"):
            for ids in ((p.agent_id,), ("other",)):
                principal = Principal("tester", role, binding, ids)
                assert principal.permits_policy(row) == principal.permits_agent(
                    p.agent_id, db
                )


def test_http_replay_compares_payload_once_under_agent_lock(db):
    from sqlalchemy import event
    from app.models.db import TransactionRecord

    p = make_policy(db)
    req = request(p, amount=5000)
    body = {
        k: getattr(req, k)
        for k in (
            "agent_id",
            "request_id",
            "merchant_name",
            "merchant_category",
            "amount",
            "stated_intent",
        )
    }
    client = TestClient(app, headers={"X-API-Key": KEY})
    url = "/transactions/evaluate"
    original = client.post(url, json=body)
    assert original.status_code == 200 and original.json()["verdict"] == "BLOCK"
    statements = []

    def record(conn, cursor, statement, *args):
        sql = " ".join(statement.lower().split())
        statements.append(sql)

    event.listen(engine, "before_cursor_execute", record)
    try:
        replay = client.post(
            url,
            json=dict(
                body,
                requested_at_hour=3,
                requested_at_iso="2020-01-01T03:00:00Z",
                raw_agent_goal="override",
            ),
        )
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert replay.status_code == 200 and replay.json() == original.json()
    reads = [
        i
        for i, sql in enumerate(statements)
        if "transactions.request_id =" in sql and sql.startswith("select ")
    ]
    assert len(reads) == 1
    lookup = statements[reads[0]]
    assert "join policies " in lookup and "join transactions " in lookup
    if engine.dialect.name == "postgresql":
        assert any("pg_advisory_xact_lock(" in sql for sql in statements[: reads[0]])
    assert client.post(url, json=dict(body, amount=1)).status_code == 409
    assert db.query(TransactionRecord).filter_by(request_id=req.request_id).count() == 1


def test_only_expiring_credentials_need_a_clock_read(db):
    from app.core.auth import locked_authority

    with patch("app.core.auth.processing_time") as clock:
        assert authenticate(KEY).subject == "shared-admin"
        assert locked_authority(db, "shared-admin").subject == "shared-admin"
        clock.assert_not_called()

    expires = datetime.now(timezone.utc) + timedelta(days=1)
    db.get(ServiceCredential, "shared-admin").expires_at = expires
    db.commit()
    with patch("app.core.auth.processing_time", return_value=expires):
        assert locked_authority(db, "shared-admin") is None
        with pytest.raises(HTTPException):
            authenticate(KEY)


def test_http_evaluation_checks_quota_once_after_auth_before_validation(
    db, monkeypatch
):
    import hashlib
    from app.core import rate_limit

    calls = []

    class Quota:
        def eval(self, script, count, key, *args):
            calls.append(key)
            if len(calls) == 3:
                raise TimeoutError
            return 0 if len(calls) == 1 else 7

    monkeypatch.setenv("RATE_LIMIT_BACKEND", "redis")
    monkeypatch.setattr(rate_limit, "shared_client", lambda url: Quota())
    client = TestClient(app)
    url = "/transactions/evaluate"
    assert client.post(url, json={}).status_code == 401
    assert not calls
    headers = {"X-API-Key": KEY}
    assert client.post(url, json={}, headers=headers).status_code == 422
    assert len(calls) == 1
    limited = client.post(url, json={}, headers=headers)
    assert limited.status_code == 429 and limited.headers["Retry-After"] == "7"
    assert client.post(url, json={}, headers=headers).status_code == 503
    assert calls == ["sentinel:rate:" + hashlib.sha256(b"shared-admin").hexdigest()] * 3


def test_locked_authority_reads_current_values_with_cached_credential(db):
    from app.core.auth import locked_authority
    from sqlalchemy import update

    old = db.get(ServiceCredential, "shared-admin")
    db.execute(
        update(ServiceCredential)
        .where(ServiceCredential.subject == old.subject)
        .values(active=False)
        .execution_options(synchronize_session=False)
    )
    assert old.active
    assert locked_authority(db, old.subject) is None


def test_credential_reads_preserve_caller_transaction(db):
    from app.core.auth import principal_for_fingerprint, digest

    credential = db.get(ServiceCredential, "shared-admin")
    credential.active = False
    db.flush()
    current = db.get_transaction()
    assert principal_for_fingerprint(digest(KEY), db) is None
    assert principal_for_subject("shared-admin", db) is None
    assert db.get_transaction() is current and current.is_active
    db.rollback()
    assert authenticate(KEY).subject == "shared-admin"


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="PostgreSQL plan cache")
def test_authentication_preserves_prepared_plans_and_resets_scope(db, monkeypatch):
    pytest.importorskip("psycopg")
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from app.core import auth

    pool = create_engine(
        engine.url.set(drivername="postgresql+psycopg"),
        pool_size=1,
        max_overflow=0,
        connect_args={"prepare_threshold": 1},
    )
    sessions = sessionmaker(bind=pool, class_=SessionLocal.class_)
    monkeypatch.setattr(auth, "SessionLocal", sessions)
    scope = text("SELECT current_setting('sentinel.scope',true)")
    try:
        for i in range(6):
            assert authenticate(KEY).subject == "shared-admin"
            assert principal_for_subject("shared-admin").role == "admin"
            reader = auth.Principal("tester", "owner", f"tenant-{i}")
            with sessions(info={"reader": reader}) as session, session.begin():
                assert json.loads(session.scalar(scope))["owner"] == reader.owner_id
            with pool.begin() as conn:
                assert not conn.scalar(scope)
        with pool.begin() as conn:
            assert (
                conn.scalar(
                    text("""
                SELECT count(*) FROM pg_prepared_statements
                WHERE statement LIKE 'SELECT %FROM service_credentials%'
                AND generic_plans + custom_plans >= 4
            """)
                )
                >= 2
            )
        db.get(ServiceCredential, "shared-admin").active = False
        db.commit()
        with pytest.raises(HTTPException) as exc:
            authenticate(KEY)
        assert exc.value.status_code == 401
    finally:
        pool.dispose()
