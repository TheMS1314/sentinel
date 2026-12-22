"""Team approvals are pinned at submission. Caller holds the agent lock."""

from datetime import datetime, timedelta
from app.core.auth import database_authority, principal_from_row
from app.core.budgets import latest, lock_organization
from app.core.intelligence import control_event, processing_time, utc
from app.core.validation import paise
from app.models.db import ServiceCredential


class ConflictError(ValueError):
    pass


def locked_plan(db, org):
    if org is not None:
        lock_organization(db, org)
        return latest(db, org)


def rules_for(plan, team):
    return plan.limits["teams"].get(team, {}).get("approvals") if plan else None


def start(db, plan, policy, request, decision, maker):
    rules = rules_for(plan, policy.owner_human_id)
    if not rules or decision.verdict == "BLOCK":
        return None
    amount = paise(request.amount)
    if decision.verdict == "APPROVE":
        if amount < rules["review_from"]:
            return None
        decision.verdict = "HOLD"
        decision.decided_by = "team_approval"
        decision.reasons = ["Team spending threshold requires independent review"]
    decision.checked_rules.append("team_approval")
    now = utc(processing_time(db))
    state = dict(
        maker=maker,
        plan_version=plan.version,
        rules=rules,
        required=2 if amount >= rules["dual_from"] else 1,
        votes=[],
        escalate_at=(now + timedelta(minutes=rules["escalate_minutes"])).isoformat(),
        expires_at=(now + timedelta(minutes=rules["expire_minutes"])).isoformat(),
    )
    control_event(db, maker, "approval_requested", request.request_id, None, state)
    return state


def progress(state, now):
    if not state:
        return None
    expired = now >= datetime.fromisoformat(state["expires_at"])
    escalated = now >= datetime.fromisoformat(state["escalate_at"])
    role = "owner" if state["votes"] else "reviewer"
    return dict(
        required=state["required"],
        approved=len(state["votes"]),
        expires_at=state["expires_at"],
        escalate_at=state["escalate_at"],
        expired=expired,
        escalated=escalated and not expired,
        next_role=None if expired else "admin" if escalated else role,
    )


def authority_error(db, tx, state, actor):
    """Lock all participants in subject order, including the incoming voter."""
    if not state or not database_authority():
        return None
    expected = {tx.submitted_by: tx.submitted_credential_version}
    expected.update({vote["subject"]: vote["version"] for vote in state["votes"]})
    rows = (
        db.query(ServiceCredential)
        .filter(ServiceCredential.subject.in_(set(expected) | {actor}))
        .order_by(ServiceCredential.subject)
        .populate_existing()
        .with_for_update()
        .all()
    )
    now = processing_time(db)
    live = {row.subject: principal_from_row(row, now=now) for row in rows}
    for subject, version in expected.items():
        principal = live.get(subject)
        if (
            not principal
            or principal.credential_version != version
            or not principal.permits_agent(tx.agent_id, db)
        ):
            return "Approval participant credential changed. Submit a new request"
    return None


def check_identity(state, actor, principal, approving):
    if not state:
        return
    if not principal or actor != principal.subject or actor == state["maker"]:
        raise ConflictError("An independent authenticated reviewer is required")
    if approving and state["votes"]:
        vote = state["votes"][0]
        if vote["subject"] == actor:
            raise ConflictError("A different second approver is required")


def approve(db, record, plan, policy, tx, request, principal, reason):
    state = record.approval_workflow
    rules = rules_for(plan, policy.owner_human_id)
    if not state and not rules:
        return True
    if (
        not state
        or rules != state["rules"]
        or record.policy_id != policy.policy_id
        or tx.merchant_version != request.merchant_version
    ):
        raise ConflictError("Approval terms changed. Submit a new request")
    now = utc(processing_time(db))
    step = progress(state, now)
    if step["expired"]:
        raise ConflictError("Approval expired. Submit a new request")
    if principal.role != step["next_role"] or (
        principal.role != "admin" and principal.owner_id != policy.owner_human_id
    ):
        raise ConflictError("Approval requires the assigned " + step["next_role"])
    vote = dict(
        subject=principal.subject,
        role=principal.role,
        version=principal.credential_version,
        reason=reason,
        at=now.isoformat(),
        escalated=step["escalated"],
        plan_version=plan.version,
    )
    votes = [*state["votes"], vote]
    record.approval_workflow = dict(state, votes=votes)
    control_event(db, principal.subject, "approval_vote", tx.request_id, None, vote)
    return len(votes) == state["required"]
