"""Run real Alembic upgrades against disposable SQLite and PostgreSQL schemas."""

import os
from pathlib import Path
import subprocess
import sys
import uuid

import pytest
import sqlalchemy as sa

from app.schema_version import SCHEMA_REVISION

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(params=["sqlite", "postgresql"])
def migration_database(request, tmp_path):
    admin = None
    schema = None
    if request.param == "postgresql":
        raw = os.environ.get("SENTINEL_TEST_DATABASE_URL", "")
        if not raw.startswith("postgresql"):
            pytest.skip("Dedicated PostgreSQL test database is not configured")
        url = sa.engine.make_url(raw)
        assert url.database.endswith("_test")
        admin = sa.create_engine(url)
        schema = "migration_" + uuid.uuid4().hex
        with admin.begin() as conn:
            conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        url = url.update_query_dict({"options": "-csearch_path=" + schema})
    else:
        url = sa.engine.make_url("sqlite:///" + str(tmp_path / "migration.sqlite"))
    engine = sa.create_engine(url)
    try:
        yield url.render_as_string(hide_password=False), engine
    finally:
        engine.dispose()
        if admin is not None:
            with admin.begin() as conn:
                conn.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
            admin.dispose()


def migrate(url, direction="upgrade", revision="head"):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(ROOT / "alembic.ini"),
            direction,
            revision,
        ],
        env=dict(os.environ, SENTINEL_DATABASE_URL=url),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def upgrade(url):
    migrate(url)


def test_risk_history_upgrade_rollback_and_rebuild(migration_database):
    from app.models.db import (
        SessionLocal,
        TransactionRecord,
        PaymentRecord,
        DecisionRecord,
    )

    url, engine = migration_database
    migrate(url, revision="0016_payment_exposure")
    with SessionLocal(bind=engine) as db:
        for state in (
            "created",
            "mock",
            "captured",
            "unknown",
            "pending",
            "processing",
            "cancelled",
            "failed",
            "expired",
        ):
            db.add(
                TransactionRecord(
                    request_id=state,
                    agent_id="prior",
                    merchant_name="shop-" + state,
                    merchant_category="grocery",
                    amount=12.34,
                    requested_at_iso="2026-01-01T00:00:00+00:00",
                    requested_at_hour=0,
                    stated_intent="test",
                )
            )
            db.flush()
            db.add(PaymentRecord(request_id=state, amount_paise=1234, state=state))
        db.add_all(
            [
                DecisionRecord(
                    request_id=rid,
                    verdict=verdict,
                    human_override=override,
                    reasons=[],
                    checked_rules=[],
                    decided_by="fixture",
                )
                for rid, verdict, override in [
                    ("pending", "HOLD", None),
                    ("created", "HOLD", "APPROVE"),
                    ("mock", "APPROVE", None),
                ]
            ]
        )
        db.commit()
        count = db.scalar(sa.text("SELECT count(*) FROM ledger_transfers"))
    for attempt in range(2):
        upgrade(url)
        with engine.begin() as conn:
            assert (
                conn.scalar(sa.text("SELECT count(*) FROM ledger_transfers")) == count
            )
            assert conn.scalar(sa.text("SELECT count(*) FROM payments")) == 9
            indexes = {i["name"] for i in sa.inspect(conn).get_indexes("decisions")}
            assert ("ix_decisions_open_holds" in indexes) == (
                engine.dialect.name == "postgresql"
            )
            open_holds = sa.text(
                "SELECT request_id FROM decisions WHERE verdict='HOLD' AND human_override IS NULL"
            )
            assert conn.scalars(open_holds).all() == ["pending"]
            with conn.begin_nested() as check:
                conn.exec_driver_sql(
                    "UPDATE decisions SET human_override='BLOCK' WHERE request_id='pending'"
                )
                assert not conn.scalars(open_holds).all()
                check.rollback()
            if engine.dialect.name == "postgresql":
                assert conn.execute(
                    sa.text(
                        "SELECT merchant_name FROM risk_observations ORDER BY merchant_name"
                    )
                ).scalars().all() == ["shop-captured", "shop-created", "shop-mock"]
            else:
                assert "risk_observations" not in sa.inspect(conn).get_table_names()
        if attempt == 0:
            migrate(url, "downgrade", "0016_payment_exposure")
            assert "risk_observations" not in sa.inspect(engine).get_table_names()
            assert "ix_decisions_open_holds" not in {
                i["name"] for i in sa.inspect(engine).get_indexes("decisions")
            }


def test_adopts_legacy_history_without_executing_payments(migration_database):
    url, engine = migration_database
    ddl = """
      CREATE TABLE policies (id INTEGER PRIMARY KEY, policy_id VARCHAR UNIQUE NOT NULL,
        agent_id VARCHAR NOT NULL, owner_human_id VARCHAR NOT NULL, version INTEGER,
        active BOOLEAN, policy_json JSON NOT NULL, created_at DATETIME);
      CREATE TABLE transactions (id INTEGER PRIMARY KEY, request_id VARCHAR UNIQUE NOT NULL,
        agent_id VARCHAR NOT NULL, merchant_name VARCHAR NOT NULL, merchant_category VARCHAR NOT NULL,
        amount FLOAT NOT NULL, requested_at_hour INTEGER NOT NULL, requested_at_iso VARCHAR NOT NULL,
        stated_intent TEXT NOT NULL, raw_agent_goal TEXT, scenario_tag VARCHAR, created_at DATETIME);
      CREATE TABLE decisions (id INTEGER PRIMARY KEY, request_id VARCHAR UNIQUE NOT NULL REFERENCES transactions(request_id),
        verdict VARCHAR NOT NULL, reasons JSON NOT NULL, checked_rules JSON NOT NULL, decided_by VARCHAR NOT NULL,
        similar_past_cases JSON, confidence FLOAT, model_version VARCHAR, razorpay_status VARCHAR,
        razorpay_ref VARCHAR, human_override VARCHAR, created_at DATETIME);
      INSERT INTO policies VALUES (1,'p1','a','owner',1,1,'{}',NULL);
      INSERT INTO transactions VALUES (1,'r1','a','m','grocery',29.29,14,'2026-01-01T14:00:00','buy groceries','buy groceries','',NULL);
      INSERT INTO decisions VALUES (1,'r1','APPROVE','[]','[]','rule_engine','[]',NULL,NULL,'created','order1',NULL,NULL);
    """
    if engine.dialect.name == "postgresql":
        ddl = ddl.replace("DATETIME", "TIMESTAMP").replace(
            "'owner',1,1,", "'owner',1,true,"
        )
    with engine.begin() as conn:
        for statement in ddl.split(";"):
            if statement.strip():
                conn.exec_driver_sql(statement)
    upgrade(url)
    with engine.connect() as conn:
        assert conn.execute(
            sa.text("SELECT amount_paise,state FROM payments")
        ).one() == (2929, "unknown")
        assert (
            conn.execute(sa.text("SELECT COUNT(*) FROM transactions")).scalar_one() == 1
        )
        assert conn.exec_driver_sql(
            "SELECT kind,debit,credit,amount_paise FROM ledger_transfers"
        ).one() == ("opening", "reserved", "available", 2929)
        if engine.dialect.name == "postgresql":
            assert conn.exec_driver_sql(
                "SELECT agent_id,budget_day,state,amount_paise FROM payment_exposure"
            ).one() == ("a", "2026-01-01", "unknown", 2929)
            assert conn.exec_driver_sql(
                "SELECT agent_id,minute,attempts FROM attempt_minutes"
            ).one() == ("a", "2026-01-01T14:00", 1)
        assert not conn.execute(sa.text("SELECT active FROM policies")).scalar_one()
    assert "policy_snapshot" in {
        c["name"] for c in sa.inspect(engine).get_columns("decisions")
    }
    if engine.dialect.name == "postgresql":
        assert isinstance(
            sa.inspect(engine).get_columns("transactions")[5]["type"], sa.Numeric
        )
    upgrade(url)


def test_creates_fresh_schema(migration_database):
    url, engine = migration_database
    upgrade(url)
    assert {
        "policies",
        "transactions",
        "decisions",
        "payments",
        "review_events",
        "browser_sessions",
        "merchant_risk_profiles",
        "threat_indicators",
        "intelligence_assessments",
        "dispatch_guard",
        "dispatch_claims",
        "finance_scan",
        "delivery_receipts",
        "risk_control_events",
    }.issubset(sa.inspect(engine).get_table_names())
    upgrade(url)


def test_upgrades_already_hardened_schema(migration_database):
    url, engine = migration_database
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(ROOT / "alembic.ini"),
            "upgrade",
            "0001_hardened",
        ],
        env=dict(os.environ, SENTINEL_DATABASE_URL=url),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "dispatch_guard" not in sa.inspect(engine).get_table_names()
    upgrade(url)
    assert "dispatch_guard" in sa.inspect(engine).get_table_names()
    with engine.connect() as conn:
        assert (
            conn.execute(
                sa.text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            == SCHEMA_REVISION
        )


def test_upgrade_preserves_existing_provider_evidence_and_keeps_refresh_opt_in(
    migration_database,
):
    url, engine = migration_database
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(ROOT / "alembic.ini"),
            "upgrade",
            "0007_provider_evidence",
        ],
        env=dict(os.environ, SENTINEL_DATABASE_URL=url),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    with engine.begin() as c:
        c.execute(
            sa.text(
                "INSERT INTO merchant_identities(merchant_id,owner_id,legal_name,category,domain,operator_reference,active,version,approved_by,updated_at) VALUES ('m','o','Shop','grocery','shop.example','operator',true,1,'admin',CURRENT_TIMESTAMP)"
            )
        )
        c.execute(
            sa.text(
                "INSERT INTO provider_bindings(binding_id,merchant_id,provider,external_id,version,updated_by,updated_at) VALUES ('b','m','recorded_future','idn:shop.example',1,'admin',CURRENT_TIMESTAMP)"
            )
        )
        c.execute(
            sa.text(
                "INSERT INTO provider_evidence(evidence_id,binding_id,binding_version,merchant_version,status,score,observed_at,fetched_at,expires_at,response_hash) VALUES ('e','b',1,1,'current',80,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,'retained-hash')"
            )
        )
    upgrade(url)
    with engine.connect() as c:
        row = c.execute(
            sa.text(
                "SELECT auto_refresh,refresh_generation,refresh_token,merchant_version FROM provider_bindings"
            )
        ).one()
        assert not row[0] and row[1] == 0 and row[2] is None and row[3] == 0
        evidence = c.execute(
            sa.text(
                "SELECT evidence_id,score,response_hash,refresh_generation FROM provider_evidence"
            )
        ).one()
        assert evidence == ("e", 80, "retained-hash", 0)


def test_tenant_directory_and_restricted_reads(migration_database):
    from datetime import datetime, timezone
    from app.core.audit_logger import AuditLogger
    from app.models.db import (
        SessionLocal,
        Organization,
        Team,
        PolicyRecord,
        TransactionRecord,
        DecisionRecord,
        PaymentRecord,
    )
    from app.core.auth import Principal

    url, engine = migration_database
    upgrade(url)
    with SessionLocal(bind=engine) as db:
        for key in ("a", "b"):
            db.add(Organization(organization_id=key, name=key, created_by="admin"))
            db.flush()
            db.add(
                Team(
                    team_id="orgteam:" + key,
                    organization_id=key,
                    name="Research",
                    created_by="admin",
                )
            )
            db.add(
                PolicyRecord(
                    policy_id=key,
                    agent_id=key,
                    owner_human_id="orgteam:" + key,
                    policy_json={},
                )
            )
            db.add(
                TransactionRecord(
                    request_id=key,
                    agent_id=key,
                    merchant_name="test",
                    merchant_category="test",
                    amount=1,
                    requested_at_iso="2026-01-01T00:00:00Z",
                    requested_at_hour=0,
                    stated_intent="test",
                )
            )
            db.flush()
            db.add(
                DecisionRecord(
                    request_id=key,
                    verdict="APPROVE",
                    reasons=[],
                    checked_rules=[],
                    decided_by="test",
                )
            )
            db.add(PaymentRecord(request_id=key, amount_paise=100, state="mock"))
        db.commit()
        assert db.query(Team).count() == 2
    if engine.dialect.name != "postgresql":
        return

    # Exercise the real migration using a non-owner without BYPASSRLS.
    role = "reader_" + uuid.uuid4().hex
    with engine.connect() as conn:
        schema = conn.exec_driver_sql("SELECT current_schema()").scalar_one()
        assert schema.startswith("migration_")
        conn.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN NOBYPASSRLS")
        conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA {schema} TO {role}")
        conn.exec_driver_sql(
            f"GRANT SELECT,INSERT ON ALL TABLES IN SCHEMA {schema} TO {role}"
        )
        conn.commit()
        try:
            with SessionLocal(bind=conn) as service:
                service.execute(sa.text(f"SET LOCAL ROLE {role}"))
                assert (
                    service.scalar(sa.text("SELECT count(*) FROM risk_observations"))
                    == 2
                )
                service.commit()
            for key in ("a", "b", "a"):
                with SessionLocal(
                    bind=conn,
                    info={"reader": Principal(key, "owner", "orgteam:" + key)},
                ) as scoped:
                    scoped.execute(sa.text(f"SET LOCAL ROLE {role}"))
                    assert (
                        scoped.execute(
                            sa.text("SELECT count(*) FROM ledger_transfers")
                        ).scalar_one()
                        == 0
                    )
                    assert (
                        scoped.scalar(sa.text("SELECT count(*) FROM payment_exposure"))
                        == 0
                    )
                    assert (
                        scoped.scalar(sa.text("SELECT count(*) FROM attempt_minutes"))
                        == 0
                    )
                    assert (
                        scoped.scalar(sa.text("SELECT count(*) FROM risk_observations"))
                        == 0
                    )
                    # A real restricted session must still see its own purchases
                    # through the source join while the service table is hidden.
                    observations = AuditLogger(scoped).risk_history(
                        key, datetime(2026, 1, 2, tzinfo=timezone.utc)
                    )
                    assert len(observations) == 1
                    assert not AuditLogger(scoped).risk_history(
                        "b" if key == "a" else "a",
                        datetime(2026, 1, 2, tzinfo=timezone.utc),
                    )
                    for model, field in [
                        (Organization, "organization_id"),
                        (Team, "organization_id"),
                        (PolicyRecord, "agent_id"),
                        (TransactionRecord, "agent_id"),
                        (DecisionRecord, "request_id"),
                        (PaymentRecord, "request_id"),
                    ]:
                        assert getattr(scoped.query(model).one(), field) == key
                    scoped.commit()
                with conn.begin():
                    conn.exec_driver_sql(f"SET LOCAL ROLE {role}")
                    assert (
                        conn.exec_driver_sql(
                            "SELECT count(*) FROM payments"
                        ).scalar_one()
                        == 0
                    )
            with SessionLocal(
                bind=conn,
                info={"reader": Principal("robot", "agent", "orgteam:b", ("a", "b"))},
            ) as scoped:
                scoped.execute(sa.text(f"SET LOCAL ROLE {role}"))
                assert scoped.query(PolicyRecord).one().agent_id == "b"
                assert scoped.query(Team).count() == 0
                with pytest.raises(sa.exc.DBAPIError, match="row-level security"):
                    scoped.execute(
                        sa.text(
                            "INSERT INTO organizations VALUES ('x','X','fake',CURRENT_TIMESTAMP)"
                        )
                    )
                scoped.rollback()
        finally:
            conn.rollback()
            conn.exec_driver_sql(f"DROP OWNED BY {role}")
            conn.exec_driver_sql(f"DROP ROLE {role}")
            conn.commit()


def test_restricted_history_plan_stops_at_limit_and_rechecks_scope(migration_database):
    """A reader with RLS must not sort the full history or reuse a prior role."""
    url, engine = migration_database
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL query plan")
    upgrade(url)
    role = "history_" + uuid.uuid4().hex
    # Use rollback to discard the temporary role, grants and fixture together.
    with engine.connect() as conn:
        schema = conn.exec_driver_sql("SELECT current_schema()").scalar_one()
        assert schema.startswith("migration_")
        conn.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN NOBYPASSRLS")
        conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA {schema} TO {role}")
        conn.exec_driver_sql(f"GRANT SELECT ON risk_observations TO {role}")
        # Seed the read model directly here to isolate planner selectivity.
        # The transition tests exercise membership via actual payment writes.
        conn.execute(
            sa.text("""
            INSERT INTO risk_observations(transaction_id,agent_id,requested_at_iso,
                amount,requested_at_hour,merchant_name,merchant_category)
            SELECT i,'agent_'||mod(i,4),
                   to_char(timestamp '2026-11-11 12:00' + i * interval '50 milliseconds',
                           'YYYY-MM-DD"T"HH24:MI:SS.US')||'+00:00',
                   1,12,'Market Sample Merchant','grocery'
            FROM generate_series(1,36000) i
        """)
        )
        conn.exec_driver_sql("ANALYZE risk_observations")
        conn.exec_driver_sql(f"SET LOCAL ROLE {role}")
        conn.exec_driver_sql("SET LOCAL plan_cache_mode = force_generic_plan")
        statement = "history_query_" + uuid.uuid4().hex
        conn.exec_driver_sql(f"""
            PREPARE {statement}(varchar,varchar) AS
            SELECT amount,requested_at_hour,merchant_name,merchant_category,requested_at_iso
            FROM risk_observations
            WHERE agent_id=$1 AND requested_at_iso<=$2
            ORDER BY requested_at_iso DESC,transaction_id DESC LIMIT 200
        """)
        execute = f"EXECUTE {statement}('agent_2','2026-12-31T12:00:00+00:00')"
        try:
            assert not conn.exec_driver_sql(execute).all()
            conn.exec_driver_sql("""SET LOCAL sentinel.scope = '{"role":"service"}'""")
            doc = conn.exec_driver_sql(
                "EXPLAIN (ANALYZE, FORMAT JSON) " + execute
            ).scalar_one()

            def nodes(plan):
                yield plan
                for child in plan.get("Plans", []):
                    yield from nodes(child)

            scans = [
                node
                for node in nodes(doc[0]["Plan"])
                if node.get("Relation Name") == "risk_observations"
            ]
            assert len(scans) == 1
            assert scans[0]["Actual Rows"] == 200
            assert scans[0]["Index Name"] == "ix_risk_observations_recent"
            for scope in ("owner", "reviewer", "agent", "service"):
                conn.execute(
                    sa.text("SET LOCAL sentinel.scope = :scope"),
                    {"scope": '{"role":"' + scope + '"}'},
                )
                assert len(conn.exec_driver_sql(execute).all()) == (
                    200 if scope == "service" else 0
                )
        finally:
            conn.exec_driver_sql(f"DEALLOCATE {statement}")


def test_transaction_scope_rechecked_by_prepared_count(migration_database):
    from app.models.db import PolicyRecord, TransactionRecord
    from sqlalchemy.orm import Session
    import json

    url, engine = migration_database
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL row security")
    migrate(url, revision="0018_review_backlog")
    with Session(engine) as db:
        for agent in ("alice", "bob"):
            db.add(
                PolicyRecord(
                    policy_id=agent,
                    agent_id=agent,
                    owner_human_id=agent,
                    policy_json={},
                )
            )
            db.add(
                TransactionRecord(
                    request_id=agent,
                    agent_id=agent,
                    merchant_name="Test",
                    merchant_category="test",
                    amount=1,
                    requested_at_iso="2026-01-01T00:00:00+00:00",
                    requested_at_hour=0,
                    stated_intent="test",
                )
            )
        db.commit()

    for direction, revision in (
        ("upgrade", "head"),
        ("downgrade", "0018_review_backlog"),
    ):
        migrate(url, direction, revision)
        role = "velocity_" + uuid.uuid4().hex
        with engine.connect() as conn:
            schema = conn.exec_driver_sql("SELECT current_schema()").scalar_one()
            assert schema.startswith("migration_")
            conn.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN NOBYPASSRLS")
            conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA {schema} TO {role}")
            conn.exec_driver_sql(f"GRANT SELECT ON transactions, policies TO {role}")
            conn.exec_driver_sql(f"SET LOCAL ROLE {role}")
            conn.exec_driver_sql("SET LOCAL plan_cache_mode = force_generic_plan")
            conn.exec_driver_sql(
                "PREPARE visible AS SELECT agent_id FROM transactions ORDER BY agent_id"
            )
            try:
                for scope, expected in [
                    ({}, []),
                    ({"role": "service"}, ["alice", "bob"]),
                    ({"role": "owner", "owner": "alice"}, ["alice"]),
                    ({"role": "agent", "owner": "bob", "agents": ["bob"]}, ["bob"]),
                    ({"role": "reviewer", "owner": "nobody"}, []),
                    ({"role": "service"}, ["alice", "bob"]),
                    ({}, []),
                ]:
                    conn.execute(
                        sa.text("SELECT set_config('sentinel.scope',:scope,true)"),
                        {"scope": json.dumps(scope)},
                    )
                    assert (
                        conn.exec_driver_sql("EXECUTE visible").scalars().all()
                        == expected
                    )
                plan = conn.exec_driver_sql("EXPLAIN EXECUTE visible").scalars().all()
                assert any("InitPlan" in line for line in plan) == (
                    direction == "upgrade"
                )
            finally:
                conn.exec_driver_sql("DEALLOCATE visible")


def test_payment_writes_roundtrip(migration_database):
    from app.models.db import TransactionRecord, PaymentRecord

    url, engine = migration_database

    def indexes():
        return {
            i["name"]: i["column_names"]
            for i in sa.inspect(engine).get_indexes("payments")
        }

    migrate(url, revision="0019_transaction_scope")
    assert indexes()["ix_payments_state"] == ["state"]
    upgrade(url)
    assert "ix_payments_state" not in indexes()
    assert indexes()["ix_payment_recovery"] == ["state", "updated_at"]
    if engine.dialect.name == "postgresql":
        with engine.connect() as conn:
            for day in ("01", "02"):
                conn.execute(
                    sa.insert(TransactionRecord).values(
                        request_id=day,
                        agent_id="agent" + day,
                        merchant_name="shop",
                        merchant_category="food",
                        amount=1,
                        requested_at_hour=0,
                        requested_at_iso=f"2026-01-{day}T00:00:00+00:00",
                        stated_intent="test",
                    )
                )
            conn.execute(
                sa.insert(PaymentRecord).values(request_id="01", amount_paise=100)
            )

            def exposure():
                return conn.exec_driver_sql(
                    "SELECT agent_id,budget_day,state,amount_paise FROM payment_exposure WHERE amount_paise > 0"
                ).all()

            assert exposure() == [("agent01", "2026-01-01", "pending", 100)]
            with conn.begin_nested() as savepoint:
                conn.exec_driver_sql(
                    "UPDATE payments SET state='processing', budget_day='2026-01-03'"
                )
                assert exposure() == [("agent01", "2026-01-03", "processing", 100)]
                conn.exec_driver_sql(
                    "UPDATE payments SET request_id='02', budget_day=NULL"
                )
                assert exposure() == [("agent02", "2026-01-02", "processing", 100)]
                conn.exec_driver_sql("DELETE FROM payments")
                assert exposure() == []
                savepoint.rollback()
            assert exposure() == [("agent01", "2026-01-01", "pending", 100)]
            conn.rollback()
    migrate(url, "downgrade", "0019_transaction_scope")
    assert indexes()["ix_payments_state"] == ["state"]
    upgrade(url)
    assert "ix_payments_state" not in indexes()


def test_exposure_scope_rechecked_by_prepared_counts(migration_database):
    import json

    url, engine = migration_database
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL row security")
    migrate(url, revision="0020_payment_writes")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO payment_exposure (agent_id,budget_day,state,amount_paise) "
            "VALUES ('alice','2026-01-01','pending',100)"
        )
        conn.exec_driver_sql(
            "INSERT INTO attempt_minutes (agent_id,minute,attempts) "
            "VALUES ('alice','2026-01-01T00:00',1)"
        )

    for direction, revision in (
        ("upgrade", "0021_exposure_scope"),
        ("downgrade", "0020_payment_writes"),
    ):
        migrate(url, direction, revision)
        role = "exposure_" + uuid.uuid4().hex
        with engine.connect() as conn:
            schema = conn.exec_driver_sql("SELECT current_schema()").scalar_one()
            assert schema.startswith("migration_")
            conn.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN NOBYPASSRLS")
            conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA {schema} TO {role}")
            conn.exec_driver_sql(
                f"GRANT SELECT ON payment_exposure, attempt_minutes TO {role}"
            )
            conn.exec_driver_sql(f"SET LOCAL ROLE {role}")
            conn.exec_driver_sql("SET LOCAL plan_cache_mode = force_generic_plan")
            for table in ("payment_exposure", "attempt_minutes"):
                conn.exec_driver_sql(
                    f"PREPARE projected(text) AS SELECT count(*) FROM {table} "
                    "WHERE agent_id = $1"
                )
                try:
                    for scope in (
                        {},
                        {"role": "service"},
                        {"role": "owner", "owner": "alice"},
                        {"role": "reviewer", "owner": "alice"},
                        {"role": "agent", "agents": ["alice"]},
                        {"role": "service"},
                        {},
                    ):
                        conn.execute(
                            sa.text("SELECT set_config('sentinel.scope',:scope,true)"),
                            {"scope": json.dumps(scope)},
                        )
                        visible = conn.exec_driver_sql(
                            "EXECUTE projected('alice')"
                        ).scalar_one()
                        assert visible == int(scope.get("role") == "service")
                    plan = conn.exec_driver_sql(
                        "EXPLAIN EXECUTE projected('alice')"
                    ).scalars()
                    assert any("InitPlan" in line for line in plan) == (
                        direction == "upgrade"
                    )
                finally:
                    conn.exec_driver_sql("DEALLOCATE projected")
