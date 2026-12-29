"""Operator-only reads of recorded decisions for independent offline review."""

from datetime import datetime, timezone
from itertools import chain
from secrets import SystemRandom

from sqlalchemy import select, text
from sqlalchemy.orm import load_only

from app.core.validation import (
    identifier,
    merchant_key,
    paise,
    validate_policy,
    validate_request,
)
from app.eval.blind_review import ReviewError
from app.eval.decision_quality import VERDICTS
from app.eval.feedback_curation import canonical_hash
from app.models.db import DecisionRecord, PolicyRecord, TransactionRecord
from app.models.policy import AgentPolicy, TransactionRequest

MAX_FRAME = 100_000
MAX_SAMPLE = 500
# Request validation needs the UTC timestamp and the identifiers. It does not
# need the agent's private raw goal or the merchant identity mapping.
REQUEST_FIELDS = (
    "request_id",
    "agent_id",
    "merchant_name",
    "merchant_category",
    "amount",
    "requested_at_hour",
    "requested_at_iso",
    "stated_intent",
)


def _project(tx, decision, policy, owner):
    """Allowlist decision-time evidence. Never serialize the ORM objects."""
    snapshot = decision.policy_snapshot
    if (
        not isinstance(snapshot, dict)
        or set(snapshot) != set(AgentPolicy.__dataclass_fields__)
        or not isinstance(snapshot["time_window"], dict)
        or set(snapshot["time_window"]) != {"start_hour", "end_hour"}
        or not isinstance(snapshot["velocity"], dict)
        or set(snapshot["velocity"]) != {"max_count", "window_minutes"}
        or any(
            type(v) is not int
            for v in (
                snapshot["version"],
                *snapshot["time_window"].values(),
                *snapshot["velocity"].values(),
            )
        )
        or type(snapshot["active"]) is not bool
        or not isinstance(snapshot["allowed_categories"], list)
        or not isinstance(snapshot["blocked_merchants"], list)
        or (
            snapshot["allowed_merchants"] is not None
            and not isinstance(snapshot["allowed_merchants"], list)
        )
        or snapshot.get("agent_id") != tx.agent_id
        or snapshot.get("owner_human_id") != owner
        or snapshot.get("policy_id") != policy.policy_id
        or snapshot.get("version") != policy.version
        or decision.policy_version != policy.version
        or decision.verdict not in VERDICTS
    ):
        raise ReviewError("Inconsistent recorded policy or verdict")
    p = AgentPolicy.from_dict(snapshot)
    validate_policy(p)
    request = TransactionRequest(**{name: getattr(tx, name) for name in REQUEST_FIELDS})
    validate_request(request)
    # Retain only the hour needed for policy review, not precise event timestamps.
    evidence = {
        "purchase": {
            "amount_paise": paise(request.amount),
            "merchant": request.merchant_name,
            "category": request.merchant_category,
            "hour_utc": request.requested_at_hour,
            "intent": request.stated_intent,
        },
        "policy": {
            "goal": p.authorized_goal,
            "active": p.active,
            "transaction_cap_paise": paise(p.max_amount_per_txn),
            "daily_cap_paise": paise(p.max_daily_total),
            "categories": p.allowed_categories,
            "permitted_merchants": p.allowed_merchants,
            "blocked_merchants": p.blocked_merchants,
            "hours_utc": [p.time_window.start_hour, p.time_window.end_hour],
            "max_attempts": p.velocity.max_count,
            "window_minutes": p.velocity.window_minutes,
        },
    }
    workflow = decision.approval_workflow or {}
    participants = [
        owner,
        tx.agent_id,
        tx.submitted_by,
        decision.resolved_by,
        workflow.get("maker"),
        *(v["subject"] for v in workflow.get("votes", [])),
    ]
    return {
        "source_id": tx.request_id,
        "original": decision.verdict,
        "excluded_reviewers": sorted({v for v in participants if v}),
        "evidence": evidence,
    }


def _mentions_identifier(record, policy_id):
    """Advisory screen only. Preserve the evidence, including merchant matches."""
    purchase = record["evidence"]["purchase"]
    policy = record["evidence"]["policy"]
    visible = chain(
        (
            purchase["merchant"],
            purchase["category"],
            purchase["intent"],
            policy["goal"],
        ),
        policy["categories"],
        policy["blocked_merchants"],
        policy["permitted_merchants"] or [],
    )
    terms = "\n".join(merchant_key(s) for s in visible)
    ids = [record["source_id"], policy_id, *record["excluded_reviewers"]]
    return any(merchant_key(value) in terms for value in ids)


def sample(db, *, owner, start, end, size):
    """Uniform sample without replacement from a single, closed owner window."""
    try:
        identifier(owner)
    except ValueError:
        raise ReviewError("Invalid owner ID") from None
    if (
        start.tzinfo is None
        or end.tzinfo is None
        or not (start < end <= datetime.now(timezone.utc))
    ):
        raise ReviewError("Use a completed window with timezone-aware timestamps")
    if type(size) is not int or not 1 <= size <= MAX_SAMPLE:
        raise ReviewError(f"Choose a sample size from 1 to {MAX_SAMPLE}")
    if db.in_transaction():
        raise ReviewError("Sampling requires a fresh session")
    start = start.astimezone(timezone.utc)
    end = end.astimezone(timezone.utc)
    with db.begin():
        if db.get_bind().dialect.name == "postgresql":
            db.execute(
                text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            )
        elif db.get_bind().dialect.name == "sqlite":
            # Explicit BEGIN also snapshots SELECTs under sqlite3 legacy transaction mode.
            db.execute(text("BEGIN"))
        else:
            raise ReviewError("Unsupported review database")
        query = (
            select(TransactionRecord, DecisionRecord, PolicyRecord)
            .select_from(TransactionRecord)
            .join(
                DecisionRecord,
                DecisionRecord.request_id == TransactionRecord.request_id,
            )
            .join(PolicyRecord, PolicyRecord.policy_id == DecisionRecord.policy_id)
            .where(
                PolicyRecord.owner_human_id == owner,
                PolicyRecord.agent_id == TransactionRecord.agent_id,
                TransactionRecord.scenario_tag == "",
                TransactionRecord.created_at >= start,
                TransactionRecord.created_at < end,
            )
        )
        # Do not inspect the original verdict, overrides or payment outcome to select cases.
        ids = list(
            db.scalars(
                query.with_only_columns(TransactionRecord.request_id)
                .order_by(TransactionRecord.id)
                .limit(MAX_FRAME + 1)
            )
        )
        if len(ids) > MAX_FRAME:
            raise ReviewError("Review window too large. Use a shorter interval")
        if len(ids) < size:
            raise ReviewError("Insufficient scoped decisions for the requested sample")
        chosen = SystemRandom().sample(ids, size)
        # Do not fetch payment references, model rationale, review notes or live policy JSON.
        selected = query.where(TransactionRecord.request_id.in_(chosen)).options(
            load_only(
                *(getattr(TransactionRecord, name) for name in REQUEST_FIELDS),
                TransactionRecord.submitted_by,
                raiseload=True,
            ),
            load_only(
                DecisionRecord.policy_snapshot,
                DecisionRecord.policy_version,
                DecisionRecord.verdict,
                DecisionRecord.resolved_by,
                DecisionRecord.approval_workflow,
                raiseload=True,
            ),
            load_only(PolicyRecord.policy_id, PolicyRecord.version, raiseload=True),
        )
        records = []
        agents, merchants = set(), set()
        mentions = 0
        for tx, decision, policy in db.execute(selected):
            record = _project(tx, decision, policy, owner)
            records.append(record)
            agents.add(tx.agent_id)
            merchants.add(merchant_key(tx.merchant_name))
            mentions += _mentions_identifier(record, policy.policy_id)
        if len(records) != size:
            raise ReviewError("Sampling frame changed during export")
    frame = {
        "method": "uniform_without_replacement",
        "start_inclusive": start.isoformat(),
        "end_exclusive": end.isoformat(),
        "eligible": len(ids),
        "population_sha256": canonical_hash(ids),
        "sampled": size,
        "sample_agents": len(agents),
        "sample_merchant_names": len(merchants),
        "possible_identifier_mentions": mentions,
    }
    return frame, records
