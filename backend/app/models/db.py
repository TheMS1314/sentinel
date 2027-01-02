"""Persistent policies, requests, decisions, reservations and review/session events.

Database records support audit reconstruction; database administrators are still
trusted. Apply Alembic migrations before starting an existing installation.
"""

import os
from datetime import datetime, timezone
from sqlalchemy import (
    create_engine,
    MetaData,
    Column,
    String,
    Integer,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    JSON,
    Text,
    Numeric,
    Float,
    UniqueConstraint,
    Index,
    CheckConstraint,
    text,
)
from sqlalchemy import event
from sqlalchemy.orm import declarative_base, relationship, sessionmaker


def now_utc():
    return datetime.now(timezone.utc)


DATABASE_URL = os.environ.get(
    "SENTINEL_DATABASE_URL", "postgresql://sentinel:sentinel@localhost:5432/sentinel"
)
from app.core.settings import database_options, dispatch_deadline

engine = create_engine(DATABASE_URL, **database_options(DATABASE_URL))

if DATABASE_URL.startswith("sqlite"):

    @event.listens_for(engine, "connect")
    def sqlite_integrity(connection, record):
        connection.execute("PRAGMA foreign_keys=ON")


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


class PolicyRecord(Base):
    __tablename__ = "policies"
    __table_args__ = (
        UniqueConstraint("agent_id", "version", name="uq_policy_agent_version"),
        Index("ix_policies_owner_agent", "owner_human_id", "agent_id"),
        Index(
            "uq_policy_active",
            "agent_id",
            unique=True,
            postgresql_where=text("active"),
            sqlite_where=text("active"),
        ),
    )
    id = Column(Integer, primary_key=True)
    policy_id = Column(String, unique=True, index=True, nullable=False)
    agent_id = Column(String, index=True, nullable=False)
    owner_human_id = Column(String, nullable=False)
    version = Column(Integer, default=1, nullable=False)
    active = Column(Boolean, default=True, nullable=False)
    policy_json = Column(JSON, nullable=False)
    created_at = Column(DateTime, default=now_utc)


class TransactionRecord(Base):
    __tablename__ = "transactions"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_positive_amount"),
        Index("ix_agent_event", "agent_id", "requested_at_iso"),
        Index("ix_transaction_processing", "agent_id", "created_at"),
        Index("ix_merchant_activity", "merchant_id", "created_at", "agent_id"),
    )
    id = Column(Integer, primary_key=True)
    request_id = Column(String, unique=True, index=True, nullable=False)
    agent_id = Column(String, index=True, nullable=False)
    merchant_name = Column(String, nullable=False)
    merchant_category = Column(String, nullable=False)
    merchant_id = Column(String, nullable=False, default="")
    merchant_version = Column(Integer, nullable=False, default=0)
    amount = Column(Numeric(14, 2), nullable=False)
    requested_at_hour = Column(Integer, nullable=False)
    requested_at_iso = Column(String, index=True, nullable=False)
    stated_intent = Column(Text, nullable=False)
    raw_agent_goal = Column(Text, default="")
    scenario_tag = Column(String, default="")
    submitted_by = Column(String, default="internal", nullable=False)
    submitted_credential_version = Column(Integer, default=1, nullable=False)
    created_at = Column(DateTime, default=now_utc)
    decision = relationship(
        "DecisionRecord", back_populates="transaction", uselist=False
    )
    intelligence = relationship(
        "IntelligenceAssessment", uselist=False, passive_deletes=True
    )


class DecisionRecord(Base):
    __tablename__ = "decisions"
    # request_id also supports the row-security lookup on scoped reads.
    __table_args__ = (
        Index(
            "ix_decisions_open_holds",
            "request_id",
            postgresql_where=text("verdict = 'HOLD' AND human_override IS NULL"),
        ).ddl_if(dialect="postgresql"),
    )
    id = Column(Integer, primary_key=True)
    request_id = Column(
        String,
        ForeignKey("transactions.request_id"),
        unique=True,
        index=True,
        nullable=False,
    )
    verdict = Column(String, nullable=False)
    reasons = Column(JSON, nullable=False)
    checked_rules = Column(JSON, nullable=False)
    decided_by = Column(String, nullable=False)
    similar_past_cases = Column(JSON, default=list)
    confidence = Column(Float, nullable=True)
    model_version = Column(String, nullable=True)
    risk_score = Column(Float, nullable=True)
    policy_id = Column(String, nullable=True)
    policy_version = Column(Integer, nullable=True)
    policy_snapshot = Column(JSON, nullable=True)
    prompt_version = Column(String, nullable=True)
    prompt_hash = Column(String, nullable=True)
    llm_mode = Column(String, nullable=True)
    token_usage = Column(JSON, nullable=True)
    razorpay_status = Column(String, default="not_sent")
    razorpay_ref = Column(String, nullable=True)
    approval_workflow = Column(JSON, nullable=True)
    human_override = Column(String, nullable=True)
    resolved_by = Column(String, nullable=True)
    resolved_at = Column(DateTime, nullable=True)
    resolution_reason = Column(Text, nullable=True)
    created_at = Column(DateTime, default=now_utc)
    transaction = relationship("TransactionRecord", back_populates="decision")


class PaymentRecord(Base):
    __tablename__ = "payments"
    __table_args__ = (Index("ix_payment_recovery", "state", "updated_at"),)
    request_id = Column(String, ForeignKey("transactions.request_id"), primary_key=True)
    state = Column(String, default="pending", nullable=False)
    amount_paise = Column(BigInteger, nullable=False)
    budget_day = Column(String, nullable=True)
    order_id = Column(String, unique=True, nullable=True)
    error = Column(Text, nullable=True)
    updated_at = Column(DateTime, default=now_utc)
    dispatch_expires_at = Column(DateTime, default=dispatch_deadline, nullable=True)
    authorization_policy_id = Column(String, nullable=True)
    authorizing_credential_version = Column(Integer, default=1, nullable=False)
    authorized_merchant_version = Column(Integer, default=0, nullable=False)


class ReviewEvent(Base):
    __tablename__ = "review_events"
    id = Column(Integer, primary_key=True)
    request_id = Column(
        String, ForeignKey("transactions.request_id"), nullable=False, unique=True
    )
    reviewer_id = Column(String, nullable=False)
    verdict = Column(String, nullable=False)
    reason = Column(Text, nullable=False)
    created_at = Column(DateTime, default=now_utc)


class BrowserSession(Base):
    __tablename__ = "browser_sessions"
    __table_args__ = (Index("ix_session_expiry", "expires_at"),)
    token_hash = Column(String, primary_key=True)
    credential_hash = Column(String, nullable=False)
    expires_at = Column(DateTime, nullable=False)


class ProviderEvent(Base):
    __tablename__ = "provider_events"
    event_id = Column(String, primary_key=True)
    payload_hash = Column(String, nullable=False)
    created_at = Column(DateTime, default=now_utc)


class MerchantRiskProfile(Base):
    __tablename__ = "merchant_risk_profiles"
    __table_args__ = (
        UniqueConstraint("owner_id", "merchant_key", name="uq_owner_merchant"),
    )
    id = Column(Integer, primary_key=True)
    owner_id = Column(String, nullable=False, index=True)
    merchant_key = Column(String, nullable=False)
    merchant_name = Column(String, nullable=False)
    domain = Column(String, nullable=False)
    cyber_risk_score = Column(Integer, nullable=False)
    source = Column(String, nullable=False)
    evidence = Column(Text, nullable=False)
    expires_at = Column(DateTime, nullable=False)
    updated_by = Column(String, nullable=False)
    updated_at = Column(DateTime, default=now_utc, nullable=False)


class ThreatIndicator(Base):
    __tablename__ = "threat_indicators"
    indicator_id = Column(String, primary_key=True)
    domain = Column(String, nullable=False, index=True)
    source = Column(String, nullable=False)
    evidence = Column(Text, nullable=False)
    confirmed = Column(Boolean, default=False, nullable=False)
    active = Column(Boolean, default=True, nullable=False)
    expires_at = Column(DateTime, nullable=False)
    updated_by = Column(String, nullable=False)
    updated_at = Column(DateTime, default=now_utc, nullable=False)


class IntelligenceAssessment(Base):
    __tablename__ = "intelligence_assessments"
    request_id = Column(
        String,
        ForeignKey("transactions.request_id", ondelete="CASCADE"),
        primary_key=True,
    )
    report = Column(JSON, nullable=False)
    created_at = Column(DateTime, default=now_utc, nullable=False)


class DispatchGuard(Base):
    __tablename__ = "dispatch_guard"
    id = Column(Integer, primary_key=True)
    version = Column(Integer, default=1, nullable=False)
    frozen = Column(Boolean, default=False, nullable=False)
    window_seconds = Column(Integer, default=60, nullable=False)
    max_dispatches = Column(Integer, nullable=True)
    max_amount_paise = Column(BigInteger, nullable=True)
    reason = Column(Text, nullable=False)
    updated_by = Column(String, nullable=False)
    updated_at = Column(DateTime, default=now_utc, nullable=False)


class DispatchClaim(Base):
    __tablename__ = "dispatch_claims"
    request_id = Column(
        String,
        ForeignKey("transactions.request_id", ondelete="CASCADE"),
        primary_key=True,
    )
    amount_paise = Column(BigInteger, nullable=False)
    claimed_at = Column(DateTime, default=now_utc, nullable=False, index=True)


class RiskControlEvent(Base):
    __tablename__ = "risk_control_events"
    id = Column(Integer, primary_key=True)
    actor_id = Column(String, nullable=False)
    kind = Column(String, nullable=False)
    entity_id = Column(String, nullable=False)
    before = Column(JSON, nullable=True)
    after = Column(JSON, nullable=False)
    created_at = Column(DateTime, default=now_utc, nullable=False)


def init_db():
    Base.metadata.create_all(engine)


def get_session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


class EvaluationJob(Base):
    __tablename__ = "evaluation_jobs"
    __table_args__ = (
        Index("ix_job_claim", "status", "lease_expires_at", "created_at"),
        Index("ix_job_batch", "batch_id", "created_at"),
        Index("ix_job_retention", "completed_at"),
    )
    job_id = Column(String, primary_key=True)
    batch_id = Column(String, nullable=True)
    submitted_by = Column(String, nullable=False)
    agent_id = Column(String, nullable=False)
    payload = Column(JSON, nullable=False)
    status = Column(String, default="QUEUED", nullable=False)
    result = Column(JSON, nullable=True)
    error = Column(String, nullable=True)
    attempts = Column(Integer, default=0, nullable=False)
    lease_token = Column(String, nullable=True)
    lease_expires_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=now_utc, nullable=False)
    updated_at = Column(DateTime, default=now_utc, nullable=False)
    completed_at = Column(DateTime, nullable=True)


class ServiceCredential(Base):
    __tablename__ = "service_credentials"
    subject = Column(String, primary_key=True)
    key_hash = Column(String, nullable=False, unique=True, index=True)
    role = Column(String, nullable=False)
    owner_id = Column(String, nullable=False, default="")
    agent_ids = Column(JSON, nullable=False, default=list)
    active = Column(Boolean, nullable=False, default=True)
    expires_at = Column(DateTime, nullable=True)
    version = Column(Integer, nullable=False, default=1)
    updated_by = Column(String, nullable=False)
    updated_at = Column(DateTime, nullable=False, default=now_utc)


class MerchantIdentity(Base):
    __tablename__ = "merchant_identities"
    merchant_id = Column(String, primary_key=True)
    owner_id = Column(String, nullable=False, index=True)
    legal_name = Column(String, nullable=False)
    category = Column(String, nullable=False)
    domain = Column(String, nullable=False)
    operator_reference = Column(Text, nullable=False)
    active = Column(Boolean, nullable=False, default=True)
    version = Column(Integer, nullable=False, default=1)
    approved_by = Column(String, nullable=False)
    updated_at = Column(DateTime, nullable=False, default=now_utc)


class Incident(Base):
    __tablename__ = "incidents"
    __table_args__ = (
        Index("ix_incident_monitor_scan", "condition_active", "last_checked_at"),
    )
    incident_id = Column(String, primary_key=True)
    fingerprint = Column(String, unique=True, nullable=False, index=True)
    kind = Column(String, nullable=False)
    entity_id = Column(String, nullable=False)
    severity = Column(String, nullable=False)
    state = Column(String, nullable=False, default="open")
    condition_active = Column(Boolean, nullable=False, default=True)
    summary = Column(Text, nullable=False)
    version = Column(Integer, nullable=False, default=1)
    assigned_to = Column(String, nullable=True)
    last_reason = Column(Text, nullable=True)
    last_checked_at = Column(DateTime, nullable=True)
    first_seen = Column(DateTime, nullable=False, default=now_utc)
    last_seen = Column(DateTime, nullable=False, default=now_utc)


class AlertDelivery(Base):
    __tablename__ = "alert_deliveries"
    __table_args__ = (Index("ix_alert_dispatch", "state", "next_attempt_at"),)
    event_id = Column(String, primary_key=True)
    incident_id = Column(String, ForeignKey("incidents.incident_id"), nullable=False)
    payload = Column(JSON, nullable=False)
    state = Column(String, nullable=False, default="pending")
    attempts = Column(Integer, nullable=False, default=0)
    next_attempt_at = Column(DateTime, nullable=False, default=now_utc)
    lease_token = Column(String, nullable=True)
    lease_expires_at = Column(DateTime, nullable=True)
    last_error = Column(String, nullable=True)
    delivered_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=now_utc)


class ProviderBinding(Base):
    __tablename__ = "provider_bindings"
    __table_args__ = (
        UniqueConstraint("merchant_id", "provider", name="uq_provider_merchant"),
        Index("ix_provider_refresh_due", "auto_refresh", "refresh_next_at"),
    )
    binding_id = Column(String, primary_key=True)
    merchant_id = Column(
        String, ForeignKey("merchant_identities.merchant_id"), nullable=False
    )
    merchant_version = Column(Integer, nullable=False, default=0)
    provider = Column(String, nullable=False)
    external_id = Column(String, nullable=False)
    version = Column(Integer, nullable=False, default=1)
    updated_by = Column(String, nullable=False)
    updated_at = Column(DateTime, nullable=False, default=now_utc)

    auto_refresh = Column(Boolean, nullable=False, default=False)
    refresh_interval_seconds = Column(Integer, nullable=False, default=300)
    refresh_next_at = Column(DateTime, nullable=False, default=now_utc)
    refresh_generation = Column(Integer, nullable=False, default=0)
    refresh_token = Column(String, nullable=True)
    refresh_lease_expires_at = Column(DateTime, nullable=True)
    refresh_status = Column(String, nullable=False, default="never")
    refresh_error = Column(String, nullable=True)


class ProviderEvidence(Base):
    __tablename__ = "provider_evidence"
    __table_args__ = (
        Index(
            "ix_provider_evidence_generation",
            "binding_id",
            "refresh_generation",
            "fetched_at",
        ),
        Index("ix_provider_evidence_lookup", "binding_id", "fetched_at"),
        Index(
            "ix_provider_source_watermark",
            "binding_id",
            "binding_version",
            "merchant_version",
            "observed_at",
        ),
    )
    evidence_id = Column(String, primary_key=True)
    binding_id = Column(
        String, ForeignKey("provider_bindings.binding_id"), nullable=False
    )
    refresh_generation = Column(Integer, nullable=False, default=0)
    binding_version = Column(Integer, nullable=False)
    merchant_version = Column(Integer, nullable=False)
    status = Column(String, nullable=False)
    score = Column(Float, nullable=True)
    observed_at = Column(DateTime, nullable=True)
    fetched_at = Column(DateTime, nullable=False, default=now_utc)
    expires_at = Column(DateTime, nullable=False)
    response_hash = Column(String, nullable=True)
    error = Column(String, nullable=True)


class Organization(Base):
    __tablename__ = "organizations"
    organization_id = Column(String, primary_key=True)
    name = Column(String, nullable=False, unique=True)
    created_by = Column(String, nullable=False)
    created_at = Column(DateTime, nullable=False, default=now_utc)


class Team(Base):
    __tablename__ = "teams"
    team_id = Column(String, primary_key=True)
    organization_id = Column(
        String, ForeignKey("organizations.organization_id"), nullable=False
    )
    name = Column(String, nullable=False)
    created_by = Column(String, nullable=False)
    created_at = Column(DateTime, nullable=False, default=now_utc)
    __table_args__ = (UniqueConstraint("organization_id", "name"),)


@event.listens_for(SessionLocal, "after_begin")
def bind_database_scope(session, transaction, connection):
    """SET LOCAL expires at commit/rollback, including on pooled connections."""
    if connection.dialect.name != "postgresql" or transaction.nested:
        return
    import json

    principal = session.info.get("reader")
    context = (
        {"role": "service"}
        if principal is None
        else {
            "role": "service" if principal.role == "admin" else principal.role,
            "owner": principal.owner_id,
            "agents": list(principal.agent_ids),
        }
    )
    # Extended-query protocol cannot bind parameters in a SET statement.
    # set_config(..., true) has identical transaction-local lifetime.
    connection.execute(
        text("SELECT set_config('sentinel.scope', :scope, true)")
        if connection.dialect.driver == "psycopg"
        else text("SET LOCAL sentinel.scope = :scope"),
        {"scope": json.dumps(context)},
    )


class BudgetPlan(Base):
    """Immutable monthly limits. A publication never clears existing commitments."""

    __tablename__ = "budget_plans"
    organization_id = Column(
        String, ForeignKey("organizations.organization_id"), primary_key=True
    )
    version = Column(Integer, primary_key=True)
    limits = Column(JSON, nullable=False)
    published_by = Column(String, nullable=False)
    published_at = Column(DateTime, nullable=False, default=now_utc)


class ApprovalDelivery(Base):
    __tablename__ = "approval_deliveries"
    __table_args__ = (
        Index("ix_approval_due", "destination", "state", "next_attempt_at"),
        Index("ix_approval_request", "request_id"),
    )
    event_id = Column(String, primary_key=True)
    request_id = Column(String, nullable=False)
    destination = Column(String, nullable=False)
    kind = Column(String, nullable=False)
    payload = Column(JSON, nullable=False)
    state = Column(String, nullable=False, default="pending")
    attempts = Column(Integer, nullable=False, default=0)
    next_attempt_at = Column(DateTime, nullable=False)
    lease_token = Column(String)
    lease_expires_at = Column(DateTime)
    last_error = Column(String)
    delivered_at = Column(DateTime)
    created_at = Column(DateTime, nullable=False, default=now_utc)


from app.models.ledger_v1 import tables as ledger_tables
from app.models.exposure_v1 import attempts_table
from app.models.exposure_v2 import table as exposure_table
from app.models.risk_observations_v1 import table as risk_observations_table

_pg_metadata = Base.metadata if engine.dialect.name == "postgresql" else MetaData()
payment_exposure = exposure_table(_pg_metadata)
attempt_minutes = attempts_table(_pg_metadata)
risk_observations = risk_observations_table(_pg_metadata)

_lines, _journal = ledger_tables(Base.metadata)


def use_payment_exposure(db):
    """Gate all service-only, payment-derived PostgreSQL projections."""
    # Only service sessions with the scope listener may read the projection.
    # Scoped readers continue to use their RLS-filtered payment records.
    return (
        db.bind.dialect.name == "postgresql"
        and isinstance(db, SessionLocal.class_)
        and db.info.get("reader") is None
    )


class SettlementLine(Base):
    __table__ = _lines


class LedgerTransfer(Base):
    __table__ = _journal


class FinanceScan(Base):
    """Shared checkpoint. No monetary authority or customer data beyond cursor IDs."""

    __tablename__ = "finance_scan"
    id = Column(Integer, primary_key=True, autoincrement=False)
    __table_args__ = (CheckConstraint("id = 1"),)
    after_id = Column(String)
    through_id = Column(String)
    started_at = Column(DateTime, nullable=False)
    checked_at = Column(DateTime, nullable=False)
    completed_at = Column(DateTime)
    checked = Column(BigInteger, nullable=False)
    flagged = Column(BigInteger, nullable=False)


class DeliveryReceipt(Base):
    """An administrator's attestation of complete delivery for a test order."""

    __tablename__ = "delivery_receipts"
    request_id = Column(String, ForeignKey("payments.request_id"), primary_key=True)
    receipt_id = Column(String, unique=True, nullable=False)
    order_id = Column(String, unique=True, nullable=False)
    merchant_id = Column(String, nullable=False)
    gross_paise = Column(BigInteger, nullable=False)
    evidence_sha256 = Column(String, unique=True, nullable=False)
    actor = Column(String, nullable=False)
    created_at = Column(DateTime, nullable=False)
    __table_args__ = (
        CheckConstraint(
            "gross_paise > 0 AND length(merchant_id)>0 AND length(evidence_sha256)=64"
        ),
    )
