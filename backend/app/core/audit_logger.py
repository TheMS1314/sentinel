"""
Sentinel Audit Logger
======================
The single write-path for recording what happened. Every transaction
request and every decision Sentinel makes goes through here -- this is
what makes the system's behavior reconstructable after the fact, which
is the whole point of an "audit trail" for a payments trust layer.

Nothing else in the codebase should write to the transactions/decisions
tables directly -- always go through AuditLogger so the log stays
complete and consistent.
"""

from __future__ import annotations
from dataclasses import fields
from typing import NamedTuple
from sqlalchemy.orm import Session
from sqlalchemy import (
    Double,
    insert,
    JSON,
    Interval,
    bindparam,
    select,
    update,
    func,
    or_,
    and_,
    case,
)
from datetime import timedelta
from app.core.validation import paise, utc_timestamp
from app.core.settings import integer
from app.core.intelligence import processing_time

from app.models.db import (
    TransactionRecord,
    DecisionRecord,
    IntelligenceAssessment,
    PaymentRecord,
    payment_exposure,
    risk_observations,
    attempt_minutes,
    use_payment_exposure,
)
from app.models.policy import TransactionRequest, Decision, HistoryItem


def _attempt_count(interior):
    agent_id = bindparam("context_agent")
    lower, upper = bindparam("lower_stamp"), bindparam("upper_stamp")
    # Both endpoints are inclusive. Count every attempt, including blocks.
    event = TransactionRecord.requested_at_iso

    def count(*interval):
        return (
            select(func.count())
            .filter(TransactionRecord.agent_id == agent_id, *interval)
            .correlate(None)
            .scalar_subquery()
        )

    if not interior:
        return count(event >= lower, event <= upper)
    first_full, last_partial = bindparam("first_full"), bindparam("last_partial")
    minutes = attempt_minutes.c
    # Include the upper minute in the trigger-maintained totals. For a
    # current authorization the indexed range beyond the cutoff is normally
    # empty, even after a burst. Historical cutoffs must exclude later rows
    # in that minute, but never rows tied with the cutoff.
    through_upper_minute = (
        select(func.coalesce(func.sum(minutes.attempts), 0))
        .filter(
            minutes.agent_id == agent_id,
            minutes.minute >= first_full,
            minutes.minute <= last_partial,
        )
        .correlate(None)
        .scalar_subquery()
    )
    return (
        count(event >= lower, event < first_full)
        + through_upper_minute
        - count(event > upper, event < bindparam("next_minute"))
    )


def _projected_context(interior):
    attempts = _attempt_count(interior)
    day = bindparam("budget_day")
    exposure = payment_exposure.c
    return select(
        func.coalesce(
            func.sum(exposure.amount_paise).filter(exposure.budget_day == day),
            0,
        ),
        attempts,
        func.bool_or(
            exposure.state.in_(("created", "mock", "captured"))
            & (exposure.amount_paise > 0)
        ),
    ).filter(
        exposure.agent_id == bindparam("context_agent"),
        exposure.state.in_(
            (
                "pending",
                "processing",
                "unknown",
                "created",
                "mock",
                "captured",
            )
        ),
    )


# No request values or query results are shared across transactions.
_RAW_ATTEMPTS = _attempt_count(False)
_CONTEXT = {interior: _projected_context(interior) for interior in (False, True)}


# Use the same decision fields for ORM writes and PostgreSQL reservations.
_DECISION_FIELDS = tuple(field.name for field in fields(Decision))


def _decision_values(decision, policy):
    return {name: getattr(decision, name) for name in _DECISION_FIELDS} | {
        "policy_snapshot": policy.to_dict() if policy else None
    }


# Each insert consumes the preceding insert's returned request ID. This
# preserves the ordinary payment triggers for ledger and budget projections.
_APPROVAL = (
    insert(DecisionRecord.__table__)
    .values(
        {key: bindparam(key) for key in (*_DECISION_FIELDS, "policy_snapshot")}
        | {"created_at": func.clock_timestamp()}
    )
    .returning(
        DecisionRecord.request_id, DecisionRecord.policy_id, DecisionRecord.created_at
    )
    .cte("approval")
)
_ASSESSMENT = (
    insert(IntelligenceAssessment.__table__)
    .from_select(
        ["request_id", "report", "created_at"],
        select(
            _APPROVAL.c.request_id,
            bindparam("assessment", type_=JSON),
            _APPROVAL.c.created_at,
        ),
    )
    .returning(IntelligenceAssessment.request_id)
    .cte("assessment")
)
_RESERVATION = (
    insert(PaymentRecord.__table__)
    .from_select(
        [
            "request_id",
            "state",
            "amount_paise",
            "budget_day",
            "authorization_policy_id",
            "authorizing_credential_version",
            "authorized_merchant_version",
            "updated_at",
            "dispatch_expires_at",
        ],
        select(
            _APPROVAL.c.request_id,
            bindparam("payment_state"),
            bindparam("reserved_paise"),
            bindparam("day"),
            _APPROVAL.c.policy_id,
            bindparam("actor_version"),
            bindparam("merchant_version"),
            _APPROVAL.c.created_at,
            _APPROVAL.c.created_at + bindparam("ttl", type_=Interval),
        ).join(_ASSESSMENT, _ASSESSMENT.c.request_id == _APPROVAL.c.request_id),
    )
    .returning(PaymentRecord.request_id)
)


# The decision update is driven solely by rows that won the payment transition.
# A capture or reconciliation that finished first leaves both records untouched.
_PAYMENT_RESULT = (
    update(PaymentRecord.__table__)
    .where(
        PaymentRecord.request_id == bindparam("dispatch_id"),
        PaymentRecord.state.in_(("processing", "unknown")),
    )
    .values(
        state=bindparam("outcome"),
        order_id=bindparam("reference"),
        error=bindparam("failure"),
    )
)
_APPLIED = (
    _PAYMENT_RESULT.values(updated_at=func.clock_timestamp())
    .returning(PaymentRecord.request_id, PaymentRecord.state, PaymentRecord.order_id)
    .cte("applied")
)
_RECORDED = (
    update(DecisionRecord.__table__)
    .where(DecisionRecord.request_id == _APPLIED.c.request_id)
    .values(razorpay_status=_APPLIED.c.state, razorpay_ref=_APPLIED.c.order_id)
    .returning(DecisionRecord.request_id)
    .cte("recorded")
)
_RECORD_RESULT = select(
    select(_APPLIED.c.request_id).exists(),
    select(_RECORDED.c.request_id).exists(),
)


def write_time(db):
    """Stamp the write in PostgreSQL without a separate clock round trip."""
    return (
        func.clock_timestamp()
        if db.bind.dialect.name == "postgresql"
        else processing_time(db)
    )


class _RiskRequest(NamedTuple):
    amount: float
    requested_at_hour: int
    merchant_name: str
    merchant_category: str


class _ApprovedObservation(NamedTuple):
    request: _RiskRequest
    is_approved_behavior = True


def _observations(rows, timestamp):
    # Keep every sample and check its own timestamp. Adjacent recurring
    # payments can share immutable values within this one snapshot.
    history = []
    previous = None
    rows = iter(rows)
    for amount, hour, merchant, category, stamp in rows:
        if utc_timestamp(stamp) > timestamp:
            continue
        key = (amount, hour, merchant, category)
        if key == previous:
            history.append(history[-1])
            continue
        history.append(
            _ApprovedObservation(_RiskRequest(float(amount), hour, merchant, category))
        )
        if len(history) == 2:
            # The first two eligible payments differ. Use the direct path
            # for the remainder instead of comparing every distinct row.
            return history + [
                _ApprovedObservation(_RiskRequest(float(value), h, name, kind))
                for value, h, name, kind, when in rows
                if utc_timestamp(when) <= timestamp
            ]
        previous = key
    return history


_APPROVED_STATES = ("created", "mock", "captured")
_RISK_HISTORY = (
    select(
        TransactionRecord.amount,
        TransactionRecord.requested_at_hour,
        TransactionRecord.merchant_name,
        TransactionRecord.merchant_category,
        TransactionRecord.requested_at_iso,
    )
    .join(PaymentRecord, PaymentRecord.request_id == TransactionRecord.request_id)
    .where(
        TransactionRecord.agent_id == bindparam("risk_agent"),
        TransactionRecord.requested_at_iso <= bindparam("risk_before"),
        PaymentRecord.state.in_(_APPROVED_STATES),
    )
    .order_by(TransactionRecord.requested_at_iso.desc(), TransactionRecord.id.desc())
    .limit(200)
)

_observation = risk_observations.c
_PROJECTED_RISK_HISTORY = (
    select(
        # The behavioral scorer consumes floats. Convert only this read,
        # keeping financial amounts and budget calculations exact.
        _observation.amount.cast(Double),
        _observation.requested_at_hour,
        _observation.merchant_name,
        _observation.merchant_category,
        _observation.requested_at_iso,
    )
    .where(
        _observation.agent_id == bindparam("risk_agent"),
        _observation.requested_at_iso <= bindparam("risk_before"),
    )
    .order_by(_observation.requested_at_iso.desc(), _observation.transaction_id.desc())
    .limit(200)
)


_APPEND_TRANSACTION = (
    insert(TransactionRecord.__table__)
    .inline()
    .values(created_at=func.clock_timestamp())
)


_REQUEST_FIELDS = tuple(field.name for field in fields(TransactionRequest))
_ATTEMPT_FIELDS = (
    *_REQUEST_FIELDS,
    "scenario_tag",
    "submitted_by",
    "submitted_credential_version",
)


def _transaction_values(request, scenario_tag, actor_id, actor_version):
    return dict(
        {name: getattr(request, name) for name in _REQUEST_FIELDS},
        scenario_tag=scenario_tag,
        submitted_by=actor_id,
        submitted_credential_version=actor_version,
    )


# PostgreSQL executes an unreferenced modifying CTE exactly once, even if
# the history SELECT returns no rows. Both see the pre-append snapshot.
_APPEND_WITH_HISTORY = _PROJECTED_RISK_HISTORY.add_cte(
    _APPEND_TRANSACTION.values(
        **{key: bindparam("append_" + key) for key in _ATTEMPT_FIELDS}
    ).cte("append_attempt")
)


class AuditLogger:
    def __init__(self, db: Session):
        self.db = db

    def log_transaction(
        self,
        request: TransactionRequest,
        scenario_tag: str = "",
        actor_id: str = "internal",
        actor_version: int = 1,
        *,
        return_record: bool = True,
    ) -> TransactionRecord | None:
        values = _transaction_values(request, scenario_tag, actor_id, actor_version)
        if not return_record and self.db.bind.dialect.name == "postgresql":
            # Keep pending writes visible. The authorization path needs neither
            # a generated primary key nor an ORM object for this append.
            self.db.flush()
            self.db.execute(_APPEND_TRANSACTION, values)
            return None
        record = TransactionRecord(**values, created_at=write_time(self.db))
        self.db.add(record)
        self.db.flush()
        return record

    def log_decision(self, decision: Decision, policy=None) -> DecisionRecord:
        record = DecisionRecord(
            **_decision_values(decision, policy), created_at=write_time(self.db)
        )
        self.db.add(record)
        self.db.flush()
        return record

    def reserve_approval(self, request, decision, policy, report, actor_version):
        """Record a final approval and its pending payment under the agent lock."""
        if (
            decision.verdict != "APPROVE"
            or decision.request_id != request.request_id
            or report is None
        ):
            raise ValueError("Reservation requires a matching assessed approval")
        ttl = timedelta(
            seconds=integer(
                "SENTINEL_APPROVAL_TTL_SECONDS", 300, minimum=30, maximum=3600
            )
        )
        amount = paise(request.amount)
        day = utc_timestamp(request.requested_at_iso).date().isoformat()
        if self.db.bind.dialect.name == "postgresql":
            result = self.db.execute(
                _RESERVATION,
                dict(
                    _decision_values(decision, policy),
                    assessment=report,
                    payment_state="pending",
                    reserved_paise=amount,
                    day=day,
                    actor_version=actor_version,
                    merchant_version=request.merchant_version,
                    ttl=ttl,
                ),
            )
            # INSERT ... SELECT rowcount can be unknown on the extended
            # protocol. Verify the durable identity, failing closed on mismatch.
            if result.scalar_one_or_none() != request.request_id:
                raise RuntimeError("Incomplete approval reservation")
            return
        self.db.add(
            IntelligenceAssessment(request_id=request.request_id, report=report)
        )
        self.log_decision(decision, policy)
        reserved_at = processing_time(self.db)
        self.db.add(
            PaymentRecord(
                request_id=request.request_id,
                amount_paise=amount,
                state="pending",
                updated_at=reserved_at,
                authorization_policy_id=policy.policy_id,
                authorizing_credential_version=actor_version,
                authorized_merchant_version=request.merchant_version,
                dispatch_expires_at=reserved_at + ttl,
                budget_day=day,
            )
        )

    def record_dispatch_result(self, request_id, status, order_id, error):
        """Return whether the gateway response won the conditional write."""
        params = dict(
            dispatch_id=request_id, outcome=status, reference=order_id, failure=error
        )
        if self.db.bind.dialect.name == "postgresql":
            changed, recorded = self.db.execute(_RECORD_RESULT, params).one()
        else:
            # SQLite cannot update two tables via a CTE. Keep the same transaction.
            changed = (
                self.db.execute(
                    _PAYMENT_RESULT.values(updated_at=write_time(self.db)), params
                ).rowcount
                == 1
            )
            recorded = changed and self.update_razorpay_status(
                request_id, status, order_id
            )
        if changed != recorded:
            self.db.rollback()
            raise RuntimeError("Payment result has no matching audit decision")
        return changed

    def update_razorpay_status(
        self, request_id: str, status: str, ref: str | None = None
    ):
        result = self.db.execute(
            update(DecisionRecord)
            .where(DecisionRecord.request_id == request_id)
            .values(razorpay_status=status, razorpay_ref=ref)
            .execution_options(synchronize_session="evaluate")
        )
        self.db.flush()
        return result.rowcount == 1

    def resolve_hold(self, request_id: str, human_verdict: str):
        """Human resolves a HOLD (HITL) -- APPROVE or BLOCK, recorded distinctly
        from the original verdict so we never lose the fact that it was held."""
        record = self.db.query(DecisionRecord).filter_by(request_id=request_id).first()
        if record:
            record.human_override = human_verdict
            self.db.flush()

    def get_recent_transactions_for_agent(
        self, agent_id: str, limit=200, before=None, approved_only=False
    ) -> list[HistoryItem]:
        # Project the history fields directly, without materializing ORM graphs.
        fields = TransactionRequest.__dataclass_fields__
        rows = (
            self.db.query(
                *(getattr(TransactionRecord, key) for key in fields),
                PaymentRecord.state,
                PaymentRecord.budget_day,
                DecisionRecord.verdict,
                DecisionRecord.human_override,
            )
            .select_from(TransactionRecord)
            .outerjoin(
                PaymentRecord, PaymentRecord.request_id == TransactionRecord.request_id
            )
            .outerjoin(
                DecisionRecord,
                DecisionRecord.request_id == TransactionRecord.request_id,
            )
            .filter(TransactionRecord.agent_id == agent_id)
        )
        if approved_only:
            rows = rows.filter(PaymentRecord.state.in_(_APPROVED_STATES))
        if before:
            rows = rows.filter(TransactionRecord.requested_at_iso <= before)
        rows = rows.order_by(TransactionRecord.requested_at_iso.desc())
        if approved_only:
            rows = rows.order_by(TransactionRecord.id.desc())
        rows = rows.limit(limit).all()
        items = []
        for row in rows:
            values = dict(zip(fields, row[: len(fields)], strict=True))
            values["amount"] = float(values["amount"])
            items.append(
                HistoryItem(
                    request=TransactionRequest(**values),
                    verdict=row.verdict or "UNKNOWN",
                    human_override=row.human_override,
                    budget_day=row.budget_day,
                    payment_status=row.state
                    or ("not_sent" if row.verdict else "unknown"),
                )
            )
        return items

    def _daily_payments(self, agent_id, day):
        return (
            self.db.query(PaymentRecord)
            .join(
                TransactionRecord,
                TransactionRecord.request_id == PaymentRecord.request_id,
            )
            .filter(
                TransactionRecord.agent_id == agent_id,
                PaymentRecord.state.in_(
                    ["pending", "processing", "unknown", "created", "mock", "captured"]
                ),
                or_(
                    PaymentRecord.budget_day == day,
                    and_(
                        PaymentRecord.budget_day.is_(None),
                        TransactionRecord.requested_at_iso.startswith(day),
                    ),
                ),
            )
        )

    def budget_totals(self, agent_id, day):
        committed, captured = (
            self._daily_payments(agent_id, day)
            .with_entities(
                func.coalesce(func.sum(PaymentRecord.amount_paise), 0),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                PaymentRecord.state == "captured",
                                PaymentRecord.amount_paise,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ),
            )
            .one()
        )
        return int(committed), int(captured)

    def evaluation_totals(self, request, policy):
        timestamp = utc_timestamp(request.requested_at_iso)
        # Count every attempt, including blocks, independently of financial
        # exposure. Both aggregates share a snapshot and one database round trip.
        start = timestamp - timedelta(minutes=policy.velocity.window_minutes)
        lower, upper = start.isoformat(), timestamp.isoformat()
        params = dict(
            context_agent=request.agent_id, lower_stamp=lower, upper_stamp=upper
        )
        day = timestamp.date().isoformat()
        if use_payment_exposure(self.db):
            # At datetime.max there is no representable next minute. Use
            # the same inclusive raw range as a single-minute window.
            interior = lower[:16] != upper[:16] and upper[:16] != "9999-12-31T23:59"
            if interior:
                params.update(
                    first_full=(start + timedelta(minutes=1)).isoformat()[:16],
                    last_partial=upper[:16],
                    next_minute=(timestamp + timedelta(minutes=1)).isoformat()[:16],
                )
            committed, count, history_exists = self.db.execute(
                _CONTEXT[interior], dict(params, budget_day=day)
            ).one()
            return int(committed), int(count), bool(history_exists)
        else:
            attempts = _RAW_ATTEMPTS.params(**params)
            committed, count = (
                self._daily_payments(request.agent_id, day)
                .with_entities(
                    func.coalesce(func.sum(PaymentRecord.amount_paise), 0), attempts
                )
                .one()
            )
        return int(committed), int(count), True

    def append_attempt(
        self, request, scenario_tag, actor_id, actor_version, *, read_history
    ):
        """Run inside the authorization transaction, before writing its decision."""
        if read_history:
            timestamp = utc_timestamp(request.requested_at_iso)
            if use_payment_exposure(self.db):
                values = _transaction_values(
                    request, scenario_tag, actor_id, actor_version
                )
                self.db.flush()
                return self._history_query(
                    request.agent_id, timestamp, _APPEND_WITH_HISTORY, values
                )
            history = self.risk_history(request.agent_id, timestamp)
        else:
            history = []
        self.log_transaction(
            request, scenario_tag, actor_id, actor_version, return_record=False
        )
        return history

    def risk_history(self, agent_id, timestamp):
        """Only created, captured or mock orders contribute behavioral observations.

        Payment state is authoritative here. Keep the full audit projection for
        callers needing decision details, intent or replay.
        """
        statement = (
            _PROJECTED_RISK_HISTORY if use_payment_exposure(self.db) else _RISK_HISTORY
        )
        return self._history_query(agent_id, timestamp, statement)

    def _history_query(self, agent_id, timestamp, statement, append=None):
        params = {"risk_agent": agent_id, "risk_before": timestamp.isoformat()}
        if append is not None:
            params.update({"append_" + k: v for k, v in append.items()})
        rows = self.db.execute(statement, params)
        return _observations(rows, timestamp)

    def evaluation_context(self, request, policy):
        committed, count, has_history = self.evaluation_totals(request, policy)
        history = self.approved_history(
            request.agent_id, utc_timestamp(request.requested_at_iso), has_history
        )
        return history, committed, count

    def approved_history(self, agent_id, timestamp, has_history):
        if not has_history:
            return []
        return self.get_recent_transactions_for_agent(
            agent_id,
            limit=200,
            before=timestamp.isoformat(),
            approved_only=True,
        )
