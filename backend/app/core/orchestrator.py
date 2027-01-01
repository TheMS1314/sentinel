"""Transactional authorization, durable payment intent and guarded human review."""

from dataclasses import asdict, fields, dataclass
from datetime import datetime, timezone, timedelta
from functools import cached_property
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import bindparam, func, insert, select, update
from app.models.policy import AgentPolicy, TransactionRequest, Decision
from app.models.db import (
    DecisionRecord,
    TransactionRecord,
    PolicyRecord,
    PaymentRecord,
    ReviewEvent,
    IntelligenceAssessment,
    DispatchClaim,
    EvaluationJob,
)
from app.core.rule_engine import RuleEngine, ESCALATE, result_to_decision
from app.core.llm_reasoner import LLMReasoner
from app.core.audit_logger import AuditLogger
from app.core.razorpay_gateway import RazorpayGateway
from app.core.behavioral_baseline import BehavioralBaseline
from app.core.risk_score import RiskScorer
from app.core.validation import validate_request, validate_policy, paise, utc_timestamp
from app.core.locking import agent_transaction
from app.core.payment_timing import phase
from app.core.budgets import organization_for_policy, shared_check, rejection
from app.core.intelligence import utc
from app.core.settings import deployment_dispatch_paused, integer
from app.core.merchant_identity import resolve as resolve_merchant, dispatch_binding
from app.core.auth import (
    database_authority,
    locked_authority,
    assert_current_principal,
)
from app.core.intelligence import (
    assess,
    dispatch_permission,
    dispatch_transaction,
    processing_time,
    confirmed_dispatch_threat,
    check_dispatch_authority,
    dispatch_context,
)
from app.rag.case_retriever import CaseRetriever, PastCase


from app.core import approvals, approval_events
from app.core.approvals import ConflictError


# PostgreSQL can journal the exact amount returned by the guarded update in
# the same statement. No matching pending payment means no claim is inserted.
_CLAIMED = (
    update(PaymentRecord.__table__)
    .where(
        PaymentRecord.request_id == bindparam("claim_id"),
        PaymentRecord.state == "pending",
        # Guard checks can wait on authority or merchant locks. Do not journal
        # a payment that expired during that wait.
        PaymentRecord.dispatch_expires_at > func.clock_timestamp(),
    )
    .values(state="processing", error=None, updated_at=func.clock_timestamp())
    .returning(PaymentRecord.request_id, PaymentRecord.amount_paise)
    .cte("claimed")
)
_RECORD_CLAIM = (
    insert(DispatchClaim.__table__)
    .from_select(
        ["request_id", "amount_paise", "claimed_at"],
        select(_CLAIMED.c.request_id, _CLAIMED.c.amount_paise, func.clock_timestamp()),
    )
    .returning(DispatchClaim.request_id)
)


def _claim_payment(db, payment):
    if db.bind.dialect.name == "postgresql":
        claimed = db.execute(
            _RECORD_CLAIM, {"claim_id": payment.request_id}
        ).scalar_one_or_none()
        if claimed is None:
            return 0
        if claimed != payment.request_id:
            raise RuntimeError("Dispatch journal request mismatch")
        return 1
    # SQLite lacks data-modifying CTEs. The surrounding transaction still
    # commits the state change and journal together.
    changed = db.execute(
        update(PaymentRecord)
        .where(
            PaymentRecord.request_id == payment.request_id,
            PaymentRecord.state == "pending",
        )
        .values(state="processing", error=None, updated_at=processing_time(db))
        .execution_options(synchronize_session=False)
    ).rowcount
    if changed:
        db.add(
            DispatchClaim(
                request_id=payment.request_id,
                amount_paise=payment.amount_paise,
                claimed_at=processing_time(db),
            )
        )
    return changed


_ACTIVE_POLICY = (
    select(PolicyRecord)
    .where(PolicyRecord.agent_id == bindparam("agent"), PolicyRecord.active)
    .execution_options(populate_existing=True)
)
# Both keys are unique. Anchor the independent lookups to one row so an
# internal request can still detect a replay without a stored policy.
_AUTHORIZATION_CONTEXT = (
    select(PolicyRecord, TransactionRecord)
    .select_from(select(1).subquery())
    .outerjoin(
        PolicyRecord,
        (PolicyRecord.agent_id == bindparam("agent")) & PolicyRecord.active,
    )
    .outerjoin(
        TransactionRecord, TransactionRecord.request_id == bindparam("replay_id")
    )
    .execution_options(populate_existing=True)
)


_TIMED_AUTHORIZATION = _AUTHORIZATION_CONTEXT.add_columns(func.clock_timestamp())


def _authorization_context(db, request, *, timed=False):
    return db.execute(
        _TIMED_AUTHORIZATION if timed else _AUTHORIZATION_CONTEXT,
        {"agent": request.agent_id, "replay_id": request.request_id},
    ).one()


def active_policy(db, agent_id):
    # Re-execute on both sides of the agent lock, refreshing the identity map.
    return db.scalar(_ACTIVE_POLICY, {"agent": agent_id})


def decision_from_record(record):
    keys = {f.name for f in fields(Decision)}
    return Decision(**{key: getattr(record, key) for key in keys})


@dataclass
class SemanticPreparation:
    policy: AgentPolicy
    request: TransactionRequest


class SentinelOrchestrator:
    def __init__(self, db: Session):
        self.db = db
        self.audit = AuditLogger(db)
        self.rule_engine = RuleEngine()
        self.gateway = RazorpayGateway()
        self.behavioral_baseline = BehavioralBaseline()
        self.risk_scorer = RiskScorer(self.behavioral_baseline)

    @cached_property
    def retriever(self):
        return CaseRetriever()

    @cached_property
    def reasoner(self):
        return LLMReasoner(case_retriever=self.retriever)

    def _refresh_case_index(self, agent_id, policy, request):
        # Rebuild a bounded index with durable policy/goal scoping. No cross-replica
        # invalidation race. Human corrections replace the original precedent.
        import os

        if os.environ.get("SENTINEL_DISABLE_RETRIEVAL") == "1":
            self.retriever.refresh([])
            return
        rows = (
            self.db.query(DecisionRecord)
            .join(DecisionRecord.transaction)
            .options(joinedload(DecisionRecord.transaction))
            .filter(
                TransactionRecord.agent_id == agent_id,
                TransactionRecord.raw_agent_goal == request.raw_agent_goal,
                DecisionRecord.policy_id == policy.policy_id,
                TransactionRecord.requested_at_iso <= request.requested_at_iso,
            )
            .order_by(DecisionRecord.id.desc())
            .limit(500)
            .all()
        )
        self.retriever.refresh(
            [
                PastCase(
                    d.request_id,
                    CaseRetriever._case_text(
                        d.transaction.merchant_category,
                        d.transaction.merchant_name,
                        d.transaction.stated_intent,
                        float(d.transaction.amount),
                    ),
                    d.human_override or d.verdict,
                    [d.resolution_reason]
                    if d.human_override and d.resolution_reason
                    else d.reasons,
                    d.transaction.merchant_category,
                    d.transaction.merchant_name,
                    float(d.transaction.amount),
                )
                for d in rows
            ]
        )

    def evaluate_transaction(
        self,
        policy: AgentPolicy,
        request: TransactionRequest,
        scenario_tag="",
        *,
        actor_id="internal",
        execute_payment=True,
        work_lease=None,
        actor_version=1,
    ) -> Decision:
        validate_request(request)
        if request.agent_id != policy.agent_id:
            raise ValueError("request and policy agent must match")
        validate_policy(policy)
        outcome = self._evaluate_locked(
            policy,
            request,
            scenario_tag,
            actor_id,
            execute_payment,
            work_lease=work_lease,
            actor_version=actor_version,
        )
        if isinstance(outcome, SemanticPreparation):
            # No advisory lock, open transaction or checked-out DB connection while
            # the provider runs. The second phase rechecks policy/budget/clock.
            semantic = self.reasoner.evaluate(outcome.policy, outcome.request)
            outcome = self._evaluate_locked(
                policy,
                request,
                scenario_tag,
                actor_id,
                execute_payment,
                semantic=(
                    outcome.policy.to_dict(),
                    semantic,
                    outcome.request.merchant_version,
                ),
                work_lease=work_lease,
                actor_version=actor_version,
            )
        if outcome.verdict == "APPROVE" and execute_payment:
            with phase("dispatch"):
                self.dispatch_payment(request.request_id)
        return outcome

    def _evaluate_locked(
        self,
        policy,
        request,
        scenario_tag,
        actor_id,
        execute_payment,
        semantic=None,
        work_lease=None,
        actor_version=1,
    ):
        with phase("authorization"), agent_transaction(self.db, request.agent_id):
            principal = None
            if actor_id != "internal" and database_authority():
                principal = locked_authority(self.db, actor_id)
                if (
                    principal is None
                    or principal.credential_version != actor_version
                    or principal.role not in ("admin", "owner", "agent")
                ):
                    raise ConflictError(
                        "Submitting authority changed before authorization"
                    )
            if work_lease is not None:
                job = (
                    self.db.query(EvaluationJob)
                    .filter_by(job_id=work_lease["job_id"])
                    .populate_existing()
                    .with_for_update()
                    .first()
                )
                if (
                    job is None
                    or job.status != "PROCESSING"
                    or job.lease_token != work_lease["token"]
                    or job.lease_expires_at is None
                    or utc(job.lease_expires_at) <= processing_time(self.db)
                ):
                    raise ConflictError(
                        "Job lease lost before authorization; durable request state must be checked"
                    )
                if processing_time(self.db) - utc(job.created_at) >= timedelta(
                    seconds=integer(
                        "SENTINEL_JOB_MAX_AGE_SECONDS", 300, minimum=30, maximum=3600
                    )
                ):
                    raise ConflictError(
                        "Job command expired before authorization; inspect durable request state"
                    )
            # This statement starts only AFTER the agent lock and authority
            # check. Keep its fresh snapshot and trusted time in one round trip.
            now = None
            if self.db.bind.dialect.name == "postgresql":
                current, existing, now = _authorization_context(
                    self.db, request, timed=True
                )
            else:
                current, existing = _authorization_context(self.db, request)
            if current:
                if principal is not None and not principal.permits_policy(current):
                    raise ConflictError(
                        "Submitting authority changed before authorization"
                    )
                policy = AgentPolicy.from_dict(current.policy_json)
            elif actor_id != "internal":
                raise ConflictError(
                    "No active policy; authorization requires a current owner policy"
                )
            if existing:
                if (existing.scenario_tag or "") != (scenario_tag or ""):
                    raise ConflictError(
                        "Request ID belongs to a different execution context"
                    )
                actual = {
                    k: float(existing.amount) if k == "amount" else getattr(existing, k)
                    for k in TransactionRequest.__dataclass_fields__
                }
                candidate = asdict(request)
                if actor_id != "internal":
                    for key in (
                        "raw_agent_goal",
                        "requested_at_iso",
                        "requested_at_hour",
                    ):
                        candidate[key] = actual[key]
                if request.merchant_id and request.merchant_id == actual["merchant_id"]:
                    for key in (
                        "merchant_name",
                        "merchant_category",
                        "merchant_version",
                    ):
                        candidate[key] = actual[key]
                if actual != candidate or not existing.decision:
                    raise ConflictError(
                        "request_id is already bound to different or incomplete data"
                    )
                decision = decision_from_record(existing.decision)
            else:
                org = organization_for_policy(self.db, policy)
                if actor_id != "internal" or org is not None:
                    # Use the processing clock AFTER the agent lock. Queue order and
                    # clock skew cannot hide an already reserved concurrent purchase.
                    if now is None:
                        now = datetime.now(timezone.utc)
                    request.requested_at_iso, request.requested_at_hour = (
                        now.isoformat(),
                        now.hour,
                    )
                if actor_id != "internal" or not request.raw_agent_goal.strip():
                    request.raw_agent_goal = policy.authorized_goal
                identity_error = resolve_merchant(self.db, policy, request)
                with phase("evaluation_totals"):
                    reserved, attempts, has_history = self.audit.evaluation_totals(
                        request, policy
                    )
                result = self.rule_engine.evaluate(
                    policy,
                    request,
                    [],
                    reserved_total_paise=reserved,
                    attempt_count=attempts,
                )
                if identity_error:
                    decision = Decision(
                        request.request_id,
                        "BLOCK",
                        [identity_error],
                        ["merchant_identity"],
                        "rule_engine",
                    )
                elif result.outcome == ESCALATE:
                    if semantic is None:
                        self._refresh_case_index(request.agent_id, policy, request)
                        return SemanticPreparation(
                            AgentPolicy.from_dict(policy.to_dict()),
                            TransactionRequest(**asdict(request)),
                        )
                    snapshot, decision, merchant_version = semantic
                    if merchant_version != request.merchant_version:
                        decision.verdict = "HOLD"
                        decision.reasons = [
                            "Merchant identity changed during semantic review"
                        ]
                        decision.checked_rules.append("merchant_identity_changed")
                    if snapshot != policy.to_dict():
                        decision.verdict = "HOLD"
                        decision.reasons = [
                            "Policy changed during semantic review; a fresh review is required"
                        ]
                        decision.checked_rules.append("semantic_policy_changed")
                else:
                    decision = result_to_decision(request, result)
                # Rule evaluation uses exact financial and velocity totals.
                # Only approvals need up to 200 behavioral observations.
                with phase("attempt_history"):
                    history = self.audit.append_attempt(
                        request,
                        scenario_tag,
                        actor_id,
                        actor_version,
                        read_history=decision.verdict == "APPROVE" and has_history,
                    )
                if decision.verdict == "APPROVE":
                    with phase("risk_score"):
                        score = self.risk_scorer.evaluate(
                            history,
                            request,
                        )
                    decision.risk_score = score.total
                    if score.is_high_risk:
                        decision.verdict = "HOLD"
                        decision.reasons.append(RiskScorer.format_reason(score))
                        decision.checked_rules.append("behavioral_baseline")
                        decision.decided_by = "behavioral_baseline"
                report = None
                if decision.verdict != "BLOCK":
                    report = assess(self.db, policy, request)
                    if report["recommendation"] in ("HOLD", "BLOCK"):
                        decision.verdict = report["recommendation"]
                        decision.reasons.extend(report["signals"])
                        decision.checked_rules.append("risk_intelligence")
                        decision.decided_by = "risk_intelligence"
                plan = (
                    approvals.locked_plan(self.db, org)
                    if decision.verdict != "BLOCK"
                    else None
                )
                if decision.verdict == "APPROVE" and org is not None:
                    failure = shared_check(
                        self.db,
                        org,
                        policy,
                        request,
                        actor_id,
                        journal=execute_payment,
                        plan=plan,
                    )
                    if failure:
                        decision.verdict = (
                            "HOLD"
                            if failure in ("budget_unassigned", "budget_clock")
                            else "BLOCK"
                        )
                        decision.reasons = [rejection(failure)]
                        decision.checked_rules.append(failure)
                        decision.decided_by = "shared_budget"
                    else:
                        decision.checked_rules.append("shared_budget")
                decision.policy_id, decision.policy_version = (
                    policy.policy_id,
                    policy.version,
                )
                workflow = approvals.start(
                    self.db, plan, policy, request, decision, actor_id
                )
                if decision.verdict == "APPROVE" and execute_payment:
                    self.audit.reserve_approval(
                        request, decision, policy, report, actor_version
                    )
                else:
                    if report is not None:
                        self.db.add(
                            IntelligenceAssessment(
                                request_id=request.request_id, report=report
                            )
                        )
                    logged = self.audit.log_decision(decision, policy)
                    if workflow:
                        logged.approval_workflow = workflow
                        if execute_payment:
                            approval_events.enqueue(
                                self.db,
                                request.request_id,
                                workflow,
                                "approval.requested",
                            )
        return decision

    def _expire_payment(self, payment):
        payment.state = "expired"
        payment.error = "Approval expired before dispatch; submit a fresh request"
        payment.updated_at = processing_time(self.db)
        self.audit.update_razorpay_status(payment.request_id, "expired", None)
        return {"status": "expired"}

    def dispatch_payment(self, request_id):
        # A durable pending row is an outbox entry. Claim before external IO.
        # Unknown outcomes must be reconciled, NEVER blindly resubmitted.
        with phase("claim"), dispatch_transaction(self.db, request_id) as guard:
            timed = self.db.bind.dialect.name == "postgresql"
            context = dispatch_context(self.db, request_id, timed=timed)
            if context is None:
                return {"status": "not_sent"}
            tx, payment = context[:2]
            if payment.state != "pending":
                return {"status": payment.state, "order_id": payment.order_id}
            now = context[2] if timed else processing_time(self.db)
            if (
                payment.dispatch_expires_at is None
                or utc(payment.dispatch_expires_at) <= now
            ):
                return self._expire_payment(payment)
            blocked = (
                (
                    "Payment dispatch is paused by this deployment"
                    if deployment_dispatch_paused()
                    else None
                )
                or check_dispatch_authority(self.db, tx, payment)
                or dispatch_binding(self.db, tx)
                or dispatch_permission(self.db, payment, guard)
                or confirmed_dispatch_threat(self.db, tx)
            )
            if blocked:
                payment.error = blocked
                payment.updated_at = processing_time(self.db)
                self.audit.update_razorpay_status(request_id, "guard_hold", None)
                return {"status": "guard_hold", "reason": blocked}
            if not timed and utc(payment.dispatch_expires_at) <= processing_time(
                self.db
            ):
                return self._expire_payment(payment)
            if _claim_payment(self.db, payment) != 1:
                # Only the rare failed conditional update needs another read.
                self.db.refresh(payment, with_for_update=True)
                if payment.state == "pending" and (
                    payment.dispatch_expires_at is None
                    or utc(payment.dispatch_expires_at) <= processing_time(self.db)
                ):
                    return self._expire_payment(payment)
                raise ConflictError("Payment dispatch claim changed concurrently")
            amount = payment.amount_paise / 100
            merchant_id = tx.merchant_id
            notes = {"request_id": request_id}
            if merchant_id:
                notes["sentinel_merchant_id"] = merchant_id
        # A freeze cannot recall a call already claimed. The global guard lock
        # is released before IO and the claim is visible to subsequent checks.
        try:
            with phase("gateway"):
                result = self.gateway.create_order(amount, request_id, notes)
        except Exception:
            result = {"status": "unknown", "order_id": None}
        if not isinstance(result, dict):
            result = {"status": "unknown"}
        status = result.get("status", "unknown")
        if status not in ("mock", "created", "failed", "unknown"):
            status = "unknown"
        reference = result.get("order_id")
        if status in ("mock", "created") and (
            not isinstance(reference, str) or not 1 <= len(reference) <= 200
        ):
            result["order_id"], status = None, "unknown"
        # The conditional write locks the payment before touching its decision.
        # A concurrent capture or reconciliation wins even if it commits while
        # this update is waiting. Recovery may have marked a slow call unknown.
        order_id = result.get("order_id")
        with phase("record_result"):
            applied = self.audit.record_dispatch_result(
                request_id, status, order_id, result.get("error")
            )
        if not applied:
            status, order_id = (
                self.db.query(PaymentRecord.state, PaymentRecord.order_id)
                .filter_by(request_id=request_id)
                .with_for_update()
                .one()
            )
        with phase("result_commit"):
            self.db.commit()
        return {"status": status, "order_id": order_id}

    def resolve_hold(
        self,
        request_id,
        human_verdict,
        *,
        reviewer_id="internal",
        reason="Human review",
        reviewer_principal=None,
    ):
        if human_verdict not in ("APPROVE", "BLOCK"):
            raise ValueError("human_verdict must be APPROVE or BLOCK")
        tx = self.db.query(TransactionRecord).filter_by(request_id=request_id).first()
        if not tx:
            raise LookupError("unknown request_id")
        with agent_transaction(self.db, tx.agent_id):
            record = (
                self.db.query(DecisionRecord)
                .filter_by(request_id=request_id)
                .populate_existing()
                .one()
            )
            if record.verdict != "HOLD" or record.human_override is not None:
                raise ConflictError("only an unresolved HOLD can be resolved")
            if human_verdict == "APPROVE":
                if tx.scenario_tag:
                    raise ConflictError("Scenario holds cannot authorize payments")
                error = approvals.authority_error(
                    self.db, tx, record.approval_workflow, reviewer_id
                )
                if error:
                    raise ConflictError(error)
            if reviewer_principal is not None:
                assert_current_principal(reviewer_principal, self.db)
            approvals.check_identity(
                record.approval_workflow,
                reviewer_id,
                reviewer_principal,
                human_verdict == "APPROVE",
            )
            if human_verdict == "APPROVE":
                p = (
                    self.db.query(PolicyRecord)
                    .filter_by(agent_id=tx.agent_id, active=True)
                    .order_by(PolicyRecord.version.desc())
                    .first()
                )
                if not p and reviewer_id != "internal":
                    raise ConflictError(
                        "No active policy; the owner must configure one before approval"
                    )
                policy = AgentPolicy.from_dict(
                    p.policy_json if p else record.policy_snapshot
                )
                request = TransactionRequest(
                    **{
                        k: float(tx.amount) if k == "amount" else getattr(tx, k)
                        for k in TransactionRequest.__dataclass_fields__
                    }
                )
                org = organization_for_policy(self.db, policy)
                # At review time current UTC clock controls budget/day/time in production.
                import os

                if (
                    org is not None
                    or reviewer_id != "internal"
                    or os.environ.get("SENTINEL_ENV") == "production"
                ):
                    now = processing_time(self.db)
                    request.requested_at_hour, request.requested_at_iso = (
                        now.hour,
                        now.isoformat(),
                    )
                identity_error = resolve_merchant(self.db, policy, request)
                if identity_error:
                    raise ConflictError(identity_error)
                reserved, attempts, _ = self.audit.evaluation_totals(request, policy)
                check = self.rule_engine.evaluate(
                    policy,
                    request,
                    [],
                    reserved_total_paise=reserved,
                    attempt_count=attempts,
                )
                if check.outcome == "BLOCK":
                    raise ConflictError(
                        "Current policy rejects approval: " + "; ".join(check.reasons)
                    )
                current_intelligence = assess(self.db, policy, request)
                if current_intelligence["recommendation"] == "BLOCK":
                    raise ConflictError("Current threat intelligence rejects approval")
                plan = approvals.locked_plan(self.db, org)
                failure = shared_check(
                    self.db, org, policy, request, reviewer_id, journal=True, plan=plan
                )
                if failure:
                    raise ConflictError(rejection(failure))
                if not approvals.approve(
                    self.db,
                    record,
                    plan,
                    policy,
                    tx,
                    request,
                    reviewer_principal,
                    reason,
                ):
                    approval_events.enqueue(
                        self.db,
                        request_id,
                        record.approval_workflow,
                        "approval.first_vote",
                    )
                    return {"status": "awaiting_second_approval"}
                deadline = processing_time(self.db) + timedelta(
                    seconds=integer(
                        "SENTINEL_APPROVAL_TTL_SECONDS", 300, minimum=30, maximum=3600
                    )
                )
                if record.approval_workflow:
                    deadline = min(
                        deadline,
                        datetime.fromisoformat(record.approval_workflow["expires_at"]),
                    )
                self.db.add(
                    PaymentRecord(
                        request_id=request_id,
                        amount_paise=paise(tx.amount),
                        state="pending",
                        updated_at=processing_time(self.db),
                        authorization_policy_id=policy.policy_id,
                        authorized_merchant_version=request.merchant_version,
                        authorizing_credential_version=reviewer_principal.credential_version
                        if reviewer_principal
                        else 1,
                        dispatch_expires_at=deadline,
                        budget_day=utc_timestamp(request.requested_at_iso)
                        .date()
                        .isoformat(),
                    )
                )
            if not tx.scenario_tag:
                approval_events.enqueue(
                    self.db,
                    request_id,
                    record.approval_workflow,
                    "approval.approved"
                    if human_verdict == "APPROVE"
                    else "approval.blocked",
                )
            record.human_override = human_verdict
            record.resolved_by, record.resolved_at = (
                reviewer_id,
                processing_time(self.db),
            )
            record.resolution_reason = reason
            self.db.add(
                ReviewEvent(
                    request_id=request_id,
                    reviewer_id=reviewer_id,
                    verdict=human_verdict,
                    reason=reason,
                )
            )
        return (
            self.dispatch_payment(request_id)
            if human_verdict == "APPROVE"
            else {"status": "blocked_by_human"}
        )
