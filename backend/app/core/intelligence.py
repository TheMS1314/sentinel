"""Local, explainable risk enrichment; no proprietary provider data is fabricated."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from app.core.payment_timing import phase
from sqlalchemy import case, bindparam, func, select, text
from sqlalchemy.orm import joinedload, load_only
from app.core.locking import agent_transaction
from app.core.validation import merchant_key
from app.models.db import (
    DecisionRecord,
    MerchantRiskProfile,
    PaymentRecord,
    ThreatIndicator,
    TransactionRecord,
    PolicyRecord,
    DispatchGuard,
    DispatchClaim,
    RiskControlEvent,
)

GUARD_LOCK = "__sentinel_dispatch_guard_v1__"


def utc(value):
    return (
        value.replace(tzinfo=timezone.utc)
        if value.tzinfo is None
        else value.astimezone(timezone.utc)
    )


def processing_time(db):
    if db.bind.dialect.name == "postgresql":
        return db.execute(text("SELECT clock_timestamp()")).scalar_one()
    return datetime.now(timezone.utc)


def guard_view(row):
    return {
        "version": row.version if row else 0,
        "frozen": row.frozen if row else False,
        "window_seconds": row.window_seconds if row else 60,
        "max_dispatches": row.max_dispatches if row else None,
        "max_amount_paise": row.max_amount_paise if row else None,
        "reason": row.reason if row else "No emergency limits configured",
        "updated_by": row.updated_by if row else None,
    }


def control_event(db, actor, kind, entity, before, after):
    db.add(
        RiskControlEvent(
            actor_id=actor, kind=kind, entity_id=entity, before=before, after=after
        )
    )


_PROFILE = select(MerchantRiskProfile).where(
    MerchantRiskProfile.owner_id == bindparam("owner"),
    MerchantRiskProfile.merchant_key == bindparam("merchant"),
)
# Preserve a trusted assessment time even when no owner-scoped profile exists.
_TIMED_PROFILE = (
    select(func.clock_timestamp(), MerchantRiskProfile)
    .select_from(select(1).subquery())
    .outerjoin(MerchantRiskProfile, _PROFILE.whereclause)
)
_OPERATOR_DOMAIN = _PROFILE.with_only_columns(MerchantRiskProfile.domain).where(
    MerchantRiskProfile.source == "operator"
)


def _assess_profiles(db, policy, request):
    """Additional signals can restrict authority, never expand it.

    Directory bindings are operator assertions, not authenticated merchant identity.
    Entity correlation is bounded to 501 recent owner-scoped events and descriptive.
    """
    signals = []
    target = merchant_key(request.merchant_name)
    params = {"owner": policy.owner_human_id, "merchant": target}
    if db.bind.dialect.name == "postgresql":
        now, profile = db.execute(_TIMED_PROFILE, params).one()
    else:
        now = processing_time(db)
        profile = db.scalar(_PROFILE, params)
    vendor = {
        "status": "unknown",
        "score": None,
        "meaning": "cyber exposure heuristic, not fraud probability",
    }
    threat = {"status": "not_assessed", "matches": []}
    verdict = "PASS"
    if profile:
        fresh = utc(profile.expires_at) > now
        vendor.update(
            status="current" if fresh else "stale",
            score=profile.cyber_risk_score,
            source=profile.source,
            evidence=profile.evidence,
            updated_by=profile.updated_by,
            updated_at=utc(profile.updated_at).isoformat(),
            domain=profile.domain,
            expires_at=utc(profile.expires_at).isoformat(),
        )
        if not fresh:
            verdict = "HOLD"
            signals.append("Merchant risk evidence is stale; refresh or review it")
        elif profile.cyber_risk_score >= 70:
            verdict = "HOLD"
            signals.append(
                "Merchant cyber exposure score is at least 70/100 (uncalibrated)"
            )
        # Exact canonical domain only. No substring or subdomain assumptions.
        rows = (
            db.query(ThreatIndicator)
            .filter_by(domain=profile.domain, active=True)
            .all()
        )
        matches = []
        stale = 0
        for row in rows:
            if utc(row.expires_at) <= now:
                stale += 1
                continue
            matches.append(
                {
                    "indicator_id": row.indicator_id,
                    "source": row.source,
                    "confirmed": row.confirmed,
                    "evidence": row.evidence,
                    "expires_at": utc(row.expires_at).isoformat(),
                }
            )
            if (
                row.confirmed
                and row.source == "operator"
                and profile.source == "operator"
            ):
                verdict = "BLOCK"
                signals.append(
                    "Operator-confirmed threat indicator matches the configured merchant domain"
                )
            else:
                if verdict != "BLOCK":
                    verdict = "HOLD"
                signals.append(
                    "Unconfirmed or synthetic threat indicator matches; human review required"
                )
        if stale and verdict == "PASS":
            verdict = "HOLD"
            signals.append(
                "Threat evidence for this domain has expired; refresh or review it"
            )
        threat = {
            "status": "matched" if matches else "stale" if stale else "no_local_match",
            "matches": matches,
            "expired_matches": stale,
            "note": "Local operator/synthetic records only; absence is not evidence of safety",
        }
    # The window follows trusted processing time, not caller-provided timestamps.
    owner_agents = (
        db.query(PolicyRecord.agent_id)
        .filter_by(owner_human_id=policy.owner_human_id)
        .distinct()
    )
    rows = (
        (
            db.query(TransactionRecord.agent_id, TransactionRecord.merchant_name)
            .filter(
                TransactionRecord.agent_id.in_(owner_agents),
                TransactionRecord.created_at >= now - timedelta(minutes=5),
                TransactionRecord.created_at <= now,
                TransactionRecord.request_id != request.request_id,
            )
            .order_by(TransactionRecord.id.desc())
            .limit(501)
            .all()
        )
        if profile is not None
        else []
    )
    truncated = len(rows) > 500
    matching = [agent for agent, name in rows[:500] if merchant_key(name) == target]
    agents = set(matching) | {request.agent_id}
    correlated = profile is not None and len(matching) >= 4 and len(agents) >= 3
    if correlated:
        if verdict != "BLOCK":
            verdict = "HOLD"
        signals.append(
            "Several agents in this owner's account are targeting the same merchant within five minutes"
        )
    return {
        "version": "sentinel-local-intelligence-v1",
        "mode": "local_evidence",
        "assessed_at": now.isoformat(),
        "recommendation": verdict,
        "coverage": "partial" if profile else "merchant_identity_unmapped",
        "signals": signals,
        "vendor": vendor,
        "threat": threat,
        "relations": {
            "enabled": profile is not None,
            "window_seconds": 300,
            "prior_matching_attempts": len(matching),
            "agents_including_current": len(agents),
            "truncated": truncated,
            "alert": correlated,
            "calibrated": False,
        },
        "providers": {
            "mastercard_decision_intelligence": "not_connected",
            "recorded_future": "not_connected",
            "riskrecon": "not_connected",
        },
    }


_GUARD = (
    select(DispatchGuard)
    .where(DispatchGuard.id == 1)
    .execution_options(populate_existing=True)
)
# GUARD_LOCK is already held. Even a missing guard must take the per-request
# lock, so anchor this query on one row. Read payment state in a NEW statement
# after the lock returns to see a concurrent winner at READ COMMITTED.
_CAPPED = DispatchGuard.max_dispatches.is_not(
    None
) | DispatchGuard.max_amount_paise.is_not(None)
_LOCK_CLAIM = (
    select(
        DispatchGuard,
        func.pg_advisory_xact_lock(
            case((_CAPPED, 1), else_=2),
            case((_CAPPED, 0), else_=func.hashtext(bindparam("rid"))),
        ),
    )
    .select_from(select(1).subquery())
    .outerjoin(DispatchGuard, DispatchGuard.id == 1)
    .execution_options(populate_existing=True)
)
_DISPATCH = (
    select(TransactionRecord, PaymentRecord)
    .join(PaymentRecord, PaymentRecord.request_id == TransactionRecord.request_id)
    .options(
        load_only(
            TransactionRecord.request_id,
            TransactionRecord.agent_id,
            TransactionRecord.merchant_id,
            TransactionRecord.merchant_name,
            TransactionRecord.submitted_by,
            TransactionRecord.submitted_credential_version,
        ),
        joinedload(TransactionRecord.decision).load_only(
            DecisionRecord.policy_snapshot,
            DecisionRecord.policy_id,
            DecisionRecord.approval_workflow,
            DecisionRecord.human_override,
            DecisionRecord.resolved_by,
        ),
    )
    .execution_options(populate_existing=True)
    .where(TransactionRecord.request_id == bindparam("dispatch_id"))
)
_TIMED_DISPATCH = _DISPATCH.add_columns(func.clock_timestamp())
_LOCKED_POLICY = (
    select(PolicyRecord.agent_id, PolicyRecord.owner_human_id, PolicyRecord.policy_id)
    .where(PolicyRecord.agent_id == bindparam("agent"), PolicyRecord.active)
    .with_for_update(read=True)
)


@contextmanager
def dispatch_transaction(db, request_id):
    """Exclude control changes until commit, including creation of the first guard."""
    with agent_transaction(db, GUARD_LOCK, shared=True):
        if db.bind.dialect.name == "postgresql":
            with phase("claim_lock"):
                guard, _ = db.execute(_LOCK_CLAIM, {"rid": request_id}).one()
        else:
            guard = db.scalar(_GUARD)
        yield guard


def dispatch_permission(db, payment, row):
    """Call under GUARD_LOCK and commit claim and payment transition together.

    A freeze prevents new claims. Calls already claimed can still finish.
    Dispatch counts include failed/unknown attempts, so failures cannot evade limits.
    """
    if row is None:
        return None  # Compatibility: no network-wide limits configured yet.
    if row.frozen:
        return "Payment dispatch is frozen: " + row.reason
    if row.max_dispatches is None and row.max_amount_paise is None:
        return None
    now = processing_time(db)
    count, total = (
        db.query(
            func.count(DispatchClaim.request_id),
            func.coalesce(func.sum(DispatchClaim.amount_paise), 0),
        )
        .filter(
            DispatchClaim.claimed_at >= now - timedelta(seconds=row.window_seconds),
        )
        .one()
    )
    if row.max_dispatches is not None and count >= row.max_dispatches:
        return "Emergency rolling dispatch-count limit reached"
    if (
        row.max_amount_paise is not None
        and total + payment.amount_paise > row.max_amount_paise
    ):
        return "Emergency rolling dispatch-amount limit reached"
    return None


def confirmed_dispatch_threat(db, tx):
    from app.models.db import MerchantIdentity

    snapshot = tx.decision.policy_snapshot
    if not snapshot:
        return None
    if tx.merchant_id:
        identity = db.get(MerchantIdentity, tx.merchant_id)
        domain = identity.domain if identity else None
    else:
        domain = db.scalar(
            _OPERATOR_DOMAIN,
            {
                "owner": snapshot["owner_human_id"],
                "merchant": merchant_key(tx.merchant_name),
            },
        )
    if (
        domain
        and db.query(ThreatIndicator)
        .filter(
            ThreatIndicator.domain == domain,
            ThreatIndicator.source == "operator",
            ThreatIndicator.confirmed.is_(True),
            ThreatIndicator.active.is_(True),
            ThreatIndicator.expires_at > processing_time(db),
        )
        .first()
    ):
        return "Current confirmed threat evidence prevents payment dispatch"
    return None


def dispatch_context(db, request_id, *, timed=False):
    """Refresh the payment, submission and decision in one snapshot after locking."""
    statement = _TIMED_DISPATCH if timed else _DISPATCH
    return db.execute(statement, {"dispatch_id": request_id}).one_or_none()


def dispatch_authority(db, request_id):
    context = dispatch_context(db, request_id)
    if context is None:
        return "Missing payment authorization"
    tx, payment = context
    return check_dispatch_authority(db, tx, payment)


def check_dispatch_authority(db, tx, payment):
    """An authorization cannot outlive revoked credentials or a replaced policy."""
    import os
    from app.core.auth import (
        principal_for_subject,
        database_authority,
        locked_authority,
    )

    from app.core.providers import assessment
    from app.models.db import MerchantIdentity

    decision = tx.decision
    if decision is None:
        return "Missing authorization decision"
    merchant = db.get(MerchantIdentity, tx.merchant_id) if tx.merchant_id else None
    if any(r["hold"] for r in assessment(db, merchant)):
        return "Provider evidence is not current and acceptable for dispatch"
    actor = (
        decision.resolved_by
        if decision.human_override == "APPROVE"
        else tx.submitted_by
    )
    if decision.approval_workflow:
        from app.core.approvals import authority_error

        state = decision.approval_workflow
        if len(state["votes"]) != state["required"] or processing_time(
            db
        ) >= datetime.fromisoformat(state["expires_at"]):
            return "Approval incomplete or expired before dispatch"
        error = authority_error(db, tx, state, actor)
        if error:
            return error
    if (
        actor in ("internal", "legacy")
        and os.environ.get("SENTINEL_ENV") != "production"
    ):
        return None
    # All mutation paths lock credential authority before policy records.
    # This makes revocation linearizable with claims without a reverse lock order.
    if database_authority():
        principal = locked_authority(db, actor)
    else:
        principal = principal_for_subject(actor)
    if (
        principal is None
        or principal.credential_version != payment.authorizing_credential_version
    ):
        return "Authorizing credential was revoked or rotated before dispatch"
    current = db.execute(_LOCKED_POLICY, {"agent": tx.agent_id}).one_or_none()
    bound_policy = payment.authorization_policy_id or decision.policy_id
    if current is None or current.policy_id != bound_policy:
        return "Owner policy changed after approval; cancel and submit a fresh request"
    roles = (
        ("admin", "owner", "reviewer")
        if decision.human_override == "APPROVE"
        else ("admin", "owner", "agent")
    )
    if principal.role not in roles or not principal.permits_policy(current):
        return "Authorizing credential no longer permits this agent"
    return None


def assess(db, policy, request):
    from app.models.db import MerchantIdentity

    identity = (
        db.get(MerchantIdentity, request.merchant_id) if request.merchant_id else None
    )
    report = _assess_profiles(db, policy, request)
    from app.core.providers import assessment

    from app.core.providers import configuration

    report["providers"].update(configuration())
    report["provider_evidence"] = assessment(db, identity)
    if any(r["hold"] for r in report["provider_evidence"]):
        if report["recommendation"] != "BLOCK":
            report["recommendation"] = "HOLD"
        report["signals"].append(
            "Required/bound provider evidence is missing, stale, invalid or elevated; refresh and review"
        )
    if not identity or identity.owner_id != policy.owner_human_id:
        return report
    now = processing_time(db)
    report["identity"] = {
        "merchant_id": identity.merchant_id,
        "version": identity.version,
        "legal_name": identity.legal_name,
        "category": identity.category,
        "domain": identity.domain,
        "approved_by": identity.approved_by,
        "verification_level": "operator_attested",
        "settlement_verified": False,
    }
    report["coverage"] = "registered_operator_identity"
    prior_domain = report["vendor"].get("domain")
    if prior_domain != identity.domain:
        if prior_domain:
            report["profile_domain_threat"] = report["threat"]
            if report["recommendation"] != "BLOCK":
                report["recommendation"] = "HOLD"
            report["signals"].append(
                "Merchant risk profile domain differs from registered identity; refresh evidence"
            )
        matches = []
        expired = 0
        for row in db.query(ThreatIndicator).filter_by(
            domain=identity.domain, active=True
        ):
            if utc(row.expires_at) <= now:
                expired += 1
                continue
            matches.append(
                {
                    "indicator_id": row.indicator_id,
                    "source": row.source,
                    "confirmed": row.confirmed,
                    "evidence": row.evidence,
                    "expires_at": utc(row.expires_at).isoformat(),
                }
            )
            confirmed = row.source == "operator" and row.confirmed
            if confirmed:
                report["recommendation"] = "BLOCK"
            elif report["recommendation"] != "BLOCK":
                report["recommendation"] = "HOLD"
            report["signals"].append(
                "Confirmed threat matches registered merchant domain"
                if confirmed
                else "Threat evidence for registered merchant requires review"
            )
        if expired and report["recommendation"] == "PASS":
            report["recommendation"] = "HOLD"
            report["signals"].append("Registered merchant threat evidence expired")
        report["threat"] = {
            "status": "matched"
            if matches
            else "stale"
            if expired
            else "no_local_match",
            "matches": matches,
            "expired_matches": expired,
            "note": "Registered domain binding; absence of local evidence does not prove safety",
        }
    owners = (
        db.query(PolicyRecord.agent_id)
        .filter_by(owner_human_id=policy.owner_human_id)
        .distinct()
    )
    activity = db.query(TransactionRecord).filter(
        TransactionRecord.agent_id.in_(owners),
        TransactionRecord.merchant_id == identity.merchant_id,
        TransactionRecord.created_at >= now - timedelta(minutes=5),
        TransactionRecord.created_at <= now,
        TransactionRecord.request_id != request.request_id,
    )
    count, agents = activity.with_entities(
        func.count(TransactionRecord.id),
        func.count(func.distinct(TransactionRecord.agent_id)),
    ).one()
    seen = (
        activity.filter(TransactionRecord.agent_id == request.agent_id).first()
        is not None
    )
    total_agents = agents + (0 if seen else 1)
    alert = count >= 4 and total_agents >= 3
    report["relations"] = {
        "enabled": True,
        "window_seconds": 300,
        "prior_matching_attempts": count,
        "agents_including_current": total_agents,
        "truncated": False,
        "alert": alert,
        "calibrated": False,
    }
    if alert:
        if report["recommendation"] != "BLOCK":
            report["recommendation"] = "HOLD"
        report["signals"].append(
            "Several owner-scoped agents target the same registered merchant"
        )
    return report
