"""Versioned administrator-only budget publication and consolidated usage."""

from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session
from app.api.authority import authorize
from app.core.auth import require_api_key, assert_current_principal, Principal
from app.core.budgets import lock_organization, latest, month_now, totals
from app.core.credential_admin import AUTH_LOCK
from app.core.intelligence import control_event, processing_time
from app.core.locking import agent_transaction
from app.core.rate_limit import enforce_rate_limit
from app.core.schemas import ID
from app.models.db import BudgetPlan, Team, Organization, get_session

router = APIRouter(
    prefix="/organizations",
    dependencies=[Depends(require_api_key), Depends(enforce_rate_limit)],
)
Paise = Annotated[int, Field(ge=0, le=1_000_000_000_000)]


class ApprovalRules(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    review_from: Paise
    dual_from: Paise
    escalate_minutes: int = Field(ge=1, le=10079)
    expire_minutes: int = Field(ge=2, le=10080)

    @model_validator(mode="after")
    def ordered(self):
        if (
            self.review_from > self.dual_from
            or self.escalate_minutes >= self.expire_minutes
        ):
            raise ValueError("Invalid approval thresholds or deadlines")
        return self


class Allocation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    department: ID
    limit: Paise
    per_agent: Paise
    approvals: ApprovalRules | None = None


class Publication(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    expected_version: int = Field(ge=0, lt=2147483647)
    organization: Paise
    departments: dict[ID, Paise] = Field(min_length=1, max_length=500)
    teams: dict[ID, Allocation] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def valid_tree(self):
        if {item.department for item in self.teams.values()} != set(self.departments):
            raise ValueError("Each department must have a team and a limit")
        return self


def snapshot(db, organization_id):
    if db.get(Organization, organization_id) is None:
        raise HTTPException(404, "Unknown organization")
    lock_organization(db, organization_id)
    plan = latest(db, organization_id)
    month = month_now(db)
    limits = plan.limits if plan else None
    return dict(
        version=plan.version if plan else 0,
        month_utc=month,
        unit="paise",
        limits=limits,
        committed=totals(db, organization_id, month, limits["teams"] if plan else {}),
    )


@router.get("/{organization_id}/budget")
def view(
    organization_id: ID,
    response: Response,
    db: Session = Depends(get_session),
    principal: Principal = Depends(require_api_key),
):
    authorize(principal)
    response.headers["Cache-Control"] = "no-store"
    return snapshot(db, organization_id)


@router.post("/{organization_id}/budget")
def publish(
    organization_id: ID,
    body: Publication,
    response: Response,
    db: Session = Depends(get_session),
    principal: Principal = Depends(require_api_key),
):
    authorize(principal)
    response.headers["Cache-Control"] = "no-store"
    # Serialize changes with team creation. All edits take credential locks
    # before the organization lock, just like the authorization path.
    with agent_transaction(db, AUTH_LOCK):
        assert_current_principal(principal, db)
        if db.get(Organization, organization_id) is None:
            raise HTTPException(404, "Unknown organization")
        lock_organization(db, organization_id)
        old = latest(db, organization_id)
        if body.expected_version != (old.version if old else 0):
            raise HTTPException(409, "Budget changed. Refresh before publishing.")
        ids = {
            row.team_id
            for row in db.query(Team.team_id).filter_by(organization_id=organization_id)
        }
        if set(body.teams) != ids:
            raise HTTPException(
                422, "Include every team in this organization exactly once"
            )
        if old and any(
            k not in body.teams or body.teams[k].department != v["department"]
            for k, v in old.limits["teams"].items()
        ):
            raise HTTPException(409, "Published department assignments are immutable")
        if old and any(
            v.get("approvals") and "approvals" not in body.teams[k].model_fields_set
            for k, v in old.limits["teams"].items()
        ):
            raise HTTPException(
                409, "Explicitly preserve approval rules or disable with null"
            )
        limits = body.model_dump(exclude={"expected_version"}, exclude_none=True)
        version = body.expected_version + 1
        db.add(
            BudgetPlan(
                organization_id=organization_id,
                version=version,
                limits=limits,
                published_by=principal.subject,
                published_at=processing_time(db),
            )
        )
        control_event(
            db,
            principal.subject,
            "budget_published",
            organization_id,
            {"version": version - 1},
            {"version": version},
        )
        db.flush()
        result = snapshot(db, organization_id)
    return result
