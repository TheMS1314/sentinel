"""Monthly INR commitments, aggregated from the existing payment ledger."""

from collections import Counter
from datetime import timezone

from sqlalchemy import bindparam, select, func, text, or_
from app.core.intelligence import control_event, processing_time
from app.core.validation import paise, utc_timestamp
from app.models.db import (
    BudgetPlan,
    PolicyRecord,
    TransactionRecord,
    PaymentRecord,
    payment_exposure,
    use_payment_exposure,
    Team,
)


def lock_organization(db, organization_id):
    """Called inside an existing agent_transaction. Never commit here.

    Two-key advisory locks are separate from the single-key agent locks.
    SQLite unit tests already hold the process-wide transaction lock.
    """
    if db.bind.dialect.name == "postgresql":
        if db.connection().get_isolation_level() != "READ COMMITTED":
            raise RuntimeError("Shared budgets require READ COMMITTED")
        db.execute(
            text(
                "SELECT pg_advisory_xact_lock(hashtext('sentinel.budget'),hashtext(:org))"
            ),
            {"org": organization_id},
        )


def organization_for_policy(db, policy):
    owner = policy.owner_human_id
    if not owner.startswith("orgteam:"):
        return None
    team = db.get(Team, owner)
    if team is None:
        raise ValueError("Managed policy has no team")
    return team.organization_id


def latest(db, org):
    return (
        db.query(BudgetPlan)
        .filter_by(organization_id=org)
        .order_by(BudgetPlan.version.desc())
        .first()
    )


def month_now(db):
    return processing_time(db).astimezone(timezone.utc).strftime("%Y-%m")


def _totals_statement(projected):
    org = bindparam("budget_org")
    month = bindparam("budget_month")
    # A policy revision must never multiply spend. Agent ownership is immutable.
    owners = (
        select(PolicyRecord.agent_id, PolicyRecord.owner_human_id)
        .join(Team, Team.team_id == PolicyRecord.owner_human_id)
        .filter(Team.organization_id == org)
        .distinct()
        .subquery()
    )
    if projected:
        source = payment_exposure.c
        day = source.budget_day
        rows = (
            select(
                owners.c.owner_human_id,
                owners.c.agent_id,
                func.sum(source.amount_paise),
            )
            .select_from(payment_exposure)
            .join(owners, owners.c.agent_id == source.agent_id)
        )
    else:
        source = PaymentRecord
        day = func.coalesce(
            PaymentRecord.budget_day, TransactionRecord.requested_at_iso
        )
        rows = (
            select(
                owners.c.owner_human_id,
                owners.c.agent_id,
                func.sum(source.amount_paise),
            )
            .select_from(PaymentRecord)
            .join(
                TransactionRecord,
                TransactionRecord.request_id == PaymentRecord.request_id,
            )
            .join(owners, owners.c.agent_id == TransactionRecord.agent_id)
        )
    return rows.filter(
        or_(
            source.state.in_(("pending", "processing", "unknown", "created")),
            source.state.in_(("captured", "mock")) & day.startswith(month + "-"),
        )
    ).group_by(owners.c.owner_human_id, owners.c.agent_id)


# Reuse SQL expressions, never balances or sessions, inside the budget lock.
_RAW_TOTALS = _totals_statement(False)
_PROJECTED_TOTALS = _totals_statement(True)


def totals(db, org, month, teams, *, projected=False):
    """Count open exposure even across rollover. Captures stay in the reservation month."""
    statement = (
        _PROJECTED_TOTALS if projected and use_payment_exposure(db) else _RAW_TOTALS
    )
    rows = db.execute(statement, {"budget_org": org, "budget_month": month})
    result = {
        "organization": 0,
        "departments": Counter(),
        "teams": Counter(),
        "agents": Counter(),
    }
    for team, agent, amount in rows:
        value = int(amount)
        result["organization"] += value
        result["teams"][team] += value
        result["agents"][agent] += value
        if team in teams:
            result["departments"][teams[team]["department"]] += value
    return result


def shared_check(db, org, policy, request, actor, *, journal, plan):
    """Check all levels under the organization lock until reservation commit."""
    if org is None:
        return None
    # Only serialize the last spending decision, never the risk or semantic work.
    stamp = utc_timestamp(request.requested_at_iso)
    if stamp.strftime("%Y-%m-%dT%H") != processing_time(db).astimezone(
        timezone.utc
    ).strftime("%Y-%m-%dT%H"):
        return "budget_clock"
    team_id = policy.owner_human_id
    if plan is None or team_id not in plan.limits["teams"]:
        return "budget_unassigned"
    limits = plan.limits
    team = limits["teams"][team_id]
    department = team["department"]
    month = utc_timestamp(request.requested_at_iso).strftime("%Y-%m")
    spend = totals(db, org, month, limits["teams"], projected=True)
    amount = paise(request.amount)
    checks = [
        ("organization", limits["organization"], spend["organization"]),
        (
            "department",
            limits["departments"][department],
            spend["departments"][department],
        ),
        ("team", team["limit"], spend["teams"][team_id]),
        ("agent", team["per_agent"], spend["agents"][request.agent_id]),
    ]
    failure = next(
        ("budget_" + name for name, limit, used in checks if used + amount > limit),
        None,
    )
    if journal:
        control_event(
            db,
            actor,
            "shared_budget_check",
            request.request_id,
            None,
            dict(
                organization_id=org,
                team_id=team_id,
                department=department,
                version=plan.version,
                month=month,
                amount_paise=amount,
                result=failure or "within_limit",
            ),
        )
    return failure


def rejection(code):
    if code == "budget_clock":
        return "UTC hour changed while checking limits. Re-evaluate with the current clock."
    if code == "budget_unassigned":
        return "A shared budget must be assigned before approval"
    return f"Monthly {code.removeprefix('budget_')} spending limit exceeded"
